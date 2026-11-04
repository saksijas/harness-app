# Review-outcome learning: design

Date: 2026-11-04. Approved by the operator on 2026-11-04 ("don't wait on me");
the decisions below are Claude's defaults, recorded so they can be changed.

## Why

Another team's PR-review bot learned what its reviews were worth from what
each re-review said about the review before it: findings fixed, findings
withdrawn (likely false positives), candidates rejected, and defects first
caught in a later round (missed earlier). A weekly brief of that fed their
calibration; instruction changes still went through a PR a person approved.

Switchboard already holds the same evidence: 055's review conversation
(`gh_review_rounds`, `gh_review_findings`: `finding #n`, `delta #n`, the
reviewer's accept / follow-up, round counts), 029's `admission.bounced` and
`admission.outcome` events, 038's same-vendor fallback mark, 056's usage rows,
and 054's nightly `crew metric put --batch`. This item reads them; it adds no
new agent behaviour.

## What

1. **An outcome per finding**, recorded when a review conversation ends.
2. **Metrics** in 054's nightly batch, total and per reviewer runtime.
3. **A weekly brief**, `switchboard review learn [--week]`, and a Home card.

**Nothing rewrites review instructions.** Instruction changes come only as
crew rule proposals (054) the operator approves and merges.

## Decisions

**D1 Outcomes.** Each finding of a conversation gets one `outcome`:

| outcome | rule |
|---|---|
| `fixed` | accepted, and the builder's last answer was a `delta` |
| `withdrawn` | accepted, and the builder's last answer was `disagree`; or accepted with no answer (an approve swept it: the reviewer dropped it with no fix claimed) |
| `stood` | not accepted when the conversation ended (merge, round cap, flagged approve) |
| `late` | first raised in round >= 2, on a file unchanged since round 1 (D2) |

Precedence: `withdrawn` beats `late` (a withdrawn finding was not a defect,
so it is not a miss); `late` beats `fixed` and `stood`. The column
`resolution` keeps the underlying fixed / withdrawn / stood, so nothing is
lost. 055 has no "candidate rejected" stage (a reviewer posts what it
finds); the nearest Switchboard signal is 029's admission bounce, whose
outcomes are reported beside the findings (D6).

**D2 Late.** A finding is late when its round >= 2, it has a path, and that
path is not in `git diff --name-only <round-1 reviewed sha> <its round's
reviewed sha>`, run in the repo's local checkout (the agents' commits live in
its object store). Git failing (a SHA only on GitHub) gives
`late_basis = 'unknown'` and the finding is not late; no GitHub call. The
operator's own findings count too: a defect the operator caught in round 2
on unchanged code is one the reviewer missed. File level, not line level:
simple and conservative (a touched file never makes a late).

**D3 When.** Recorded (upsert per finding, per PR) when the conversation
ends: the round becomes `approved`, `capped`, or a flagged approve (029:
`done`), and again when the PR watcher sees the merge (`merged` supersedes
the earlier end). A PR closed without merging keeps what was recorded.
Only while `review.github_conversation` is on (no rows otherwise). Never
raises into the review flow: a failure is logged.

**D4 Who reviewed.** Per finding, the reviewer of the round it was raised
in: `reviewer_agent`, its runtime (`compose_agents.runtime`), its account
(newest run's account, else the agent's), and `fallback = 1` when 038 moved
it to Claude (`review_fallback.mark`). Also per finding: `severity`,
`file_kind` (D5), `source`, `path`, the text (300 chars), the PR URL.

**D5 File kind.** `none` (no path), `test` (a `tests/` or `test/` dir,
`test_*`, `*_test.*`, `*.test.*`, `*.spec.*`), `docs` (`docs/`, `.md`, `.rst`,
`.txt`), `config` (`.yaml`, `.yml`, `.toml`, `.json`, `.ini`, `.cfg`,
`.lock`), else `code`.

**D6 Metrics.** Migration 42 adds `review_outcomes` (one row per finding)
and `review_conversations` (one row per PR: rounds, end, reviewer runtime,
review tokens, merged). 054's nightly batch adds, from the rows recorded
that UTC day, under `switchboard.review.`:

- `findings`, `fp_rate` (withdrawn / all), `miss_rate` (late / all),
  `rounds_per_pr`, `tokens_per_merged_pr` (the review agents' counted
  tokens, 056's rule, of the conversations ended by a merge);
- each again as `<name>.<runtime>` (e.g. `review.fp_rate.codex`);
- 029: `review.admission.bounced.<role>` and
  `review.admission.outcome.<role>.<outcome>`, each also `.<runtime>`
  (the agent's runtime), from that day's events.

A rate with no findings that day is left out (like 054's `fix_rounds`).

**D7 The brief is an artifact, not a Core PR.** `switchboard review learn
[--week YYYY-Www] [--json] [--out PATH]` prints the ISO week's brief (UTC,
Monday to Sunday; default this week) as Markdown; `--out` writes it, for
example to `docs/protocol/learning/<week>.md` in the operator's checkout,
which the operator commits in a PR if they want it kept. Why: Core opening a
docs PR every week would be a new write path and weekly review noise in a
solo repo; the brief is input to the operator and to crew's learner (which
already gets the metrics), not a rule. `GET /api/review/learning?week=` gives
the same brief to the web. The brief: counts per outcome; per runtime the
false-positive rate, miss rate, rounds per PR and tokens per merged PR; the
top 5 withdrawn patterns and the top 5 late patterns (pattern = severity +
file kind), each with up to 3 examples (PR link, `finding #n`, text); and the
line "Instruction changes come only as crew rule proposals you approve."

**D8 Home card.** "Review learning": this week's findings, false-positive
and miss rate per runtime, the top withdrawn and top late pattern, and the
command for the full brief. Hidden while the week has no rows.

**D9 Nothing edits instructions.** The module writes only its two tables.
The E2E world checks the protocol manifest's rule files are byte-identical
before and after, and no `protocol_reviews` row appears.

## Not in scope

Line-level late detection; LLM clustering of finding texts; Core opening the
brief's PR; any automatic change to prompts, personas or the review
checklist.

## Tests

Each task's own tests; one E2E world (a 055 conversation where one finding is
fixed, one withdrawn and one late: the outcomes and metrics are right, the
nightly batch carries them to the fake crew, the brief lists them, nothing
edits review instructions); neighbouring suites by name (055, 029, 054, 056,
crew adapter); ruff. No full suite, no CI.
