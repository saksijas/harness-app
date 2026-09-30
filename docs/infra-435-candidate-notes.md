# INFRA-435 candidate notes: cap the context of the seats INFRA-436 cannot reach

Measured 2026-09-23 about 07:30Z, last 24 h, all local Claude Code transcripts
(`~/.claude-max-*/projects/**/*.jsonl`). Everything was read-only. Nothing
touched the live state database except `sqlite3 -readonly` queries.

## 1. Baseline

### The issue's verifier, run as it stands

`python3 ~/.local/share/hermes-orchestrator/operator-tools/token-cost.py 24`:

| kind | cache_read | output | msgs | ctx/msg |
| --- | --- | --- | --- | --- |
| subagent | 8,900,192,627 | 19,530,609 | 48,412 | 183,842 |
| lead/coordinator | 6,618,755,118 | 15,253,374 | 14,911 | 443,884 |
| **total** | **15,518,947,745** | 34,783,983 | 63,323 | |

The last recorded snapshot (`usage/token-history.jsonl`, 2026-09-23T04:52Z)
agrees: 13.57B total, with lead/coordinator at 443,924 ctx/msg.

### Two counting errors in the verifier (read this before comparing numbers)

1. **Every API call is counted about twice.** Claude Code writes one JSONL line
   per content block (thinking, text, each tool_use), and every one of those
   lines carries the same `message.usage`. Counting distinct
   `(message.id, requestId)` gives lead 7,525 calls / 3.40B (the raw count is
   1.98x that), and subagents 24,683 / 4.59B (1.96x).
2. **The window leaks.** A file counts in full if it was *modified* in the
   window, so an old lead session pulls in its whole history. Filtering each
   call by its own `timestamp` gives the strict 24 h figures below.

| kind (dedup, strict 24 h) | cache_read | API calls | ctx/call |
| --- | --- | --- | --- |
| lead/coordinator | 2,608,201,026 | 5,415 | 481,662 |
| subagent | 4,596,638,898 | 24,807 | 185,296 |
| **total** | **7,204,839,924** | 30,222 | |

The real daily bill is about **7.2B**, not 15.5B. Ratios such as ctx/msg are
nearly unaffected, because both the numerator and the denominator are doubled.
Totals and message counts are not, and that includes "messages per submitted
candidate". Every before/after below uses the deduplicated, strict-window
method, so the comparison uses one method throughout. The verifier lives
outside this repo, so fixing it is follow-up 4.

### What the lead context is made of, and what the harness injects

Carry-weighted over the lead sessions (each item's bytes x the API calls it
stays in context until the next compaction):

| source | share of lead cache reads (approx.) | owner |
| --- | --- | --- |
| harness fixed prefix (appended role package 18-25 KB, one MCP tool) | ~1% | this issue, low yield (section 4) |
| harness CLI output (`packet-fetch`, `intake-*`, `status`, `work-graph`, ...) | ~2% | follow-up 5 |
| leads' own raw `sqlite3` reads of `state.db` | ~6% | INFRA-436 slice 4 |
| turns started by `HERMES_CONTROL_READY` `lead_input.received` (seat-notice loop) | 16.6% (565M) | INFRA-507, merged 06:04Z |
| Stop-hook re-offers of stale assignments (same packet up to 17 times) | ~5% | INFRA-493 |
| Reviewer self-armed `Monitor` polling for packets | ~12% (408M) | INFRA-495 |
| subagent-completion and background-task notifications | ~15% + ~7% | INFRA-438 / lead behaviour |

Harness-injected per-message context is **not** where the cost is. The fixed
prefix the harness composes is about 1% of a 480k context. The expensive items
are the size of the context (INFRA-436 plus this candidate) and wakes that
start a full-context turn for nothing. The wake-driven items are already owned
by the issues named above.

## 2. The lever: cap the seats that never pass a managed launch

INFRA-436 capped leads through `CLAUDE_CODE_AUTO_COMPACT_WINDOW` in the
**managed launch env**. Its own notes said the Coordinator was not covered
("a different boundary and a different slice"). The measurement shows the gap
is larger than the Coordinator alone. Every seat without a `managed_launches`
row is uncapped: the Coordinator (`6624d833`, earlier `ae7a7e29`) and both
hand-launched Reviewers (`bfc59df2`, `26268240`, `bb2a1028`, `5998a992`;
INFRA-495 records why they are hand-launched). In the strict 24 h window they
account for **45% of the lead bill**:

| lead seats (dedup, strict 24 h) | API calls | cache_read | ctx/call |
| --- | --- | --- | --- |
| managed (INFRA-436 env applies at next launch) | 2,776 | 1,418,125,517 | 510,852 |
| **unmanaged (Coordinator, hand-launched Reviewers)** | **2,580** | **1,173,778,444** | **454,952** |

### Change

`hermes-orchestrator hooks-install` already owns each managed profile's
`settings.json` (hooks and `preferredNotifChannel`). It now also writes Claude
Code's own `autoCompactWindow` setting, from the **same** policy field
INFRA-436 uses (`policy.lead_context_ceiling_tokens`, default 200,000):

* `src/hermes_orchestrator/hook_install.py`: `HookInstaller(...,
  context_ceiling_tokens=)`. A positive value is written, reported
  `installed`/`repaired`, and idempotent. `0` (the policy's "disabled")
  removes the key and reports it `retired`. `None` leaves the key untouched.
  `None` is what every other caller passes, including the seat-store seed
  (whose seat-private directories hold only managed launches) and classic
  installs. A malformed value is refused before any write.
* `src/hermes_orchestrator/cli.py` `_hooks_install`: passes the policy value.

Why this reaches the right seats and no others: the installed binary
(2.1.280, `aC(model, setting)`) resolves the window as launch env first, then
the `autoCompactWindow` setting, then client data, experiment and model
default. A managed seat therefore keeps exactly the ceiling its launch env
carries, and INFRA-436's authority is unchanged. Only a seat without the env,
the Coordinator and hand-launched Reviewers, reads the setting.

### Estimated effect (replay of real growth steps)

Each unmanaged session's per-call context sequence was replayed under a
200,000 window. Compaction fires at `window - 13,000`, which is the binary's
summary buffer. The floor after compaction is the session's own observed
post-compaction context, clamped to 45k-75k. Each compaction is charged one
extra full-context read.

| unmanaged seats | ctx/call | cache_read/day |
| --- | --- | --- |
| before (measured) | 454,952 | 1,173,778,444 |
| after (replay @200k) | 125,626 | 324,117,230 |
| **saved** | **-72%** | **~850M/day** (about 1.9B/day in the verifier's inflated units) |

This is the largest remaining lever that belongs to INFRA-435. 33 compactions
per day across these seats, against about 2,580 calls.

When INFRA-495 lands and Reviewers launch through `start-lane --lane review`,
they get the env ceiling and this setting stops mattering for them. What
remains is the Coordinator: `ae7a7e29` 555k→131k and `6624d833` 413k→122k
per call, together **about 500M/day**.

How to verify after activation: re-run `token-cost.py 24` and the
deduplicated, strict-window count above a day later. Coordinator and Reviewer
sessions should read about 120-130k ctx/call, down from 413-600k.

### Tests (through the real entry point)

`tests/test_hook_install.py`: `hooks-install --json` via `cli.main` writes the
policy's ceiling into every profile, reports it, and leaves the managed hooks
still verifying. A re-run changes nothing. With
`lead_context_ceiling_tokens: 0` in `policies.yaml`, `hooks-install` retires
the key. Installer-level tests cover repair on a policy change, `None` leaving
an operator's own `/autocompact` value alone, classic installs never writing
the key, foreign settings surviving, and malformed values refused with no
write.

Review contract, applicable cases: normal success, replay (no-op), follow-on
(0 clears). There is no stale input, competing writer, or interrupted external
action beyond the existing atomic settings write.

### Caveats (operator-facing)

* **Live effect on the next turn.** Claude Code re-reads the setting at a turn
  start. After the next `hooks-install`, a running Coordinator or Reviewer
  above about 187k compacts at its next turn. That is intended, but it is a
  one-time compaction of a live seat. Run `hooks-install` at a quiet moment,
  or set the policy to 0 first to defer it.
* **Hook-adoption readback.** Any `hooks-install` that changes a profile's
  `settings.json` makes already-running **managed** seats on that profile read
  `SEAT_PREDATES_SETTINGS` in `lane-intent recover-existing` until
  `adopt-hooks`. That is existing behaviour for every settings change, but
  this change triggers it once per profile.
* **Process-wide, like INFRA-436.** Subagents of an unmanaged seat compact at
  the same 200k window (the measured subagent mean is about 185k).
* **Operator `/autocompact`.** On a managed profile, the next `hooks-install`
  overwrites an operator's own `/autocompact` value. The policy field is the
  supported way to change it.
* **Replay limits.** The replay assumes growth steps are unchanged under the
  cap and uses a clamped floor. INFRA-436 measured the same method at a 3.72x
  reduction for managed leads.

## 3. Follow-ups, with estimated yield (dedup tokens/day unless stated)

1. **INFRA-495, the Reviewer packet wake.** Reviewers poll `review-context`
   from a Coordinator-instructed `Monitor` every 60 s. That produced about 350
   events per day: packet published, `pending_packet=none`, and "Monitor
   expired, re-arm". Each one is a turn at about 450k. **About 408M/day**, 12%
   of the lead bucket. No packet id seen by a Monitor was also delivered by a
   harness wake. Managed Reviewer launch would also bring them under the env
   ceiling.
2. **INFRA-493, stale assignment re-offers.** A refused `intake-ack` for a done
   or in-review issue re-offers on every Stop: 152 turns/day, same packet up to
   17 times. **About 165M/day.**
3. **INFRA-507, the seat-notice loop.** `lead_input.received` hit 2,806 ops
   per 24 h (2,449 on one seat), driving turns worth 565M/day. Merged 06:04Z.
   Confirm the drop in the next snapshot; the hourly rate was already
   505 → 76 → 40 → 13.
4. **Fix the verifier.** In `operator-tools/token-cost.py`, deduplicate by
   `(message.id, requestId)` and filter by each line's `timestamp`. This
   changes no bill, only the truth of every acceptance number in
   INFRA-435/436/437/438 (15.5B → 7.2B). Record both in
   `token-history.jsonl` for one cycle so the trend is not broken.
5. **Harness read surfaces.** Leads' hand-written `sqlite3` against `state.db`
   costs about 213M/day. The largest questions are about reviewer and merge
   queue state (`wake_deliveries`, `ci_merge_ledger`, `reviewer_channels`),
   which fits INFRA-436 slice 4, a bounded answer. Harness CLI output totals
   about 77M/day. `packet-fetch` prints the candidate identity twice (a
   `FABLE_READY` line and the same fields as JSON), and `intake-ack` echoes the
   whole packet the lead just fetched. Worth about 20-30M/day together.
6. **Fixed prefix under the cap.** Once seats are capped, the fixed prefix
   (about 45-58k tokens at the first call) is about 40% of a 125k mean, so
   each 1k tokens cut is worth about 0.4-0.8% of the lead bill. Candidates:
   * the Chrome integration prompt, 29 KB, on profiles with
     `claudeInChromeDefaultEnabled` (max-b, max-d). `--no-chrome` was **not**
     applied, because pr2 children used Chrome tools.
   * the Ponytail and superpowers SessionStart hooks, 11 KB, re-injected
     after every compaction and into every subagent.
   * the lead and merger role packages, 18-25 KB.
7. **Concurrency versus drain (issue item 4).** 100 PRs were published
   against 64 merges in 24 h, so up to 36 re-submissions; stale versus
   correction is not yet attributed. At the INFRA-436-measured ~346 lead
   calls per candidate, each avoidable resubmission costs about 40-170M
   depending on the cap. This needs attribution before a policy change.
8. **Notifications.** Subagent completions (about 426M) and background-task
   notices start a full-context lead turn each. Batching belongs to INFRA-438
   (lead-side as well as child-side).
