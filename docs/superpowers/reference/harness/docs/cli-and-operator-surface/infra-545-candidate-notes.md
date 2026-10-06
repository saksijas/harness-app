# INFRA-545 candidate notes: capability registry, command cards, Coordinator contract

## Design

- **Registry**: `src/hermes_orchestrator/capabilities.py` holds `CAPABILITIES`,
  a module-level table keyed by CLI subcommand path (or
  `hermes-command <intent>` for an intent). Each entry carries the roles it is
  carded for, a one-line purpose, read/write access and the refusal codes it
  can raise. Parameters are never hand-written: they come from the real
  argparse parser (`cli._parser()`) for subcommands and from the
  HermesCommand pydantic models for intents. Refusal codes must be in
  `refusals.REFUSALS` or `refusals.PENDING_CLEAR` (INFRA-544).
- **Cards**: `render_card(role)` renders a card of at most 40 lines per role
  (Builder 20, Reviewer 28, Coordinator 40, harness lane 14). The card is
  written at the top of each role's checked-in prompt, between
  `<!-- command-card:begin role=...; generated: ... -->` and
  `<!-- command-card:end -->` markers. To regenerate, run
  `uv run python -m hermes_orchestrator.capabilities --write`; `--check` exits
  1 on a stale card.
- **Loading**: no loader change. The cards live inside the `prompts/*.md`
  files that `seat_packages._resolve_snapshot` (via `_PROMPT_FILES` and
  `_RUNTIME_PROMPT_FILES`) and the legacy `--append-system-prompt-file` lanes
  already hand to every launched seat. Both runtimes of a role carry the same
  card: claude-merger.md and codex-merger.md; claude-coordinator.md and
  hermes-orchestrator.md. No new config key.
- **Coordinator contract**: `prompts/claude-coordinator.md`, loaded through
  the package path `_RUNTIME_PROMPT_FILES[("orchestrator", "claude-code")]`
  and `claude_coordinator_pane_command`. It now has "Reading durable state"
  (explain / stuck / work-context / board in place of raw DB reads, with
  `sqlite3 -readonly` only as a reported fallback) and "Command rules",
  replacing the hand-written command templates and JSON intent catalogue that
  the card now carries. The hermes runtime prompt `hermes-orchestrator.md`
  gets the same card and a read-commands paragraph.
- **Prose shrink**: in the Builder and both Reviewer prompts, command syntax
  moved to the cards and the prose kept the judgement rules. A second pass
  removed prose that restated the card or `docs/review-contract.md` (which is
  appended to the launch contract) and merged rules stated several times into
  one sentence. Examples: the `env` sentence, the review contract's field list
  in the Reviewer prose, the duplicated cumulative-head and redesignate rules
  in the aggregate paragraph, and the lead's separate operating-model and
  submission paragraphs. Pinned phrases
  whose commands moved are now pinned on the card instead:
  - `test_merger_prompt::test_card_states_aggregate_pr_integrate_flags`;
  - `test_lead_prompt::test_reconcile_input_guidance_present`;
  - the `test_orchestrator_workspace` intent-catalogue tests, which now parse
    the card.
- **Staleness test**: `tests/test_capability_cards.py`. It runs with the
  normal `tests/` suite, so CI runs it. It covers:
  - regenerating and diffing the cards;
  - that every registry command exists;
  - that every refusal code is enumerated;
  - that every launched prompt opens with its role's card;
  - the 40-line card limit;
  - that Builder and Reviewer launch contracts stay below the pre-INFRA-545
    baseline.

## Launch-contract tokens (approximation)

Tokens are approximated as characters / 4, with no tokenizer, by
`tools/launch_contract_tokens.py`. The script measures the role prompt, plus
the review contract for the Builder and the Reviewer. Only compare these
numbers with each other.

| Launch contract | Before (d8a640a4) chars / ~tokens | After chars / ~tokens | Change |
|---|---|---|---|
| Builder (claude-lead.md + review contract) | 21,466 / 5,366 | 19,125 / 4,781 | -10.9% |
| Reviewer, claude (claude-merger.md + review contract) | 31,229 / 7,807 | 25,795 / 6,449 | -17.4% |
| Reviewer, codex (codex-merger.md + review contract) | 27,212 / 6,803 | 22,949 / 5,737 | -15.7% |
| Coordinator, claude-code (claude-coordinator.md) | 21,922 / 5,480 | 22,344 / 5,586 | +1.9% |
| Coordinator, hermes (hermes-orchestrator.md) | 3,355 / 839 | 7,860 / 1,965 | +134% (card added) |
| Harness lane (claude-harness.md) | 1,765 / 441 | 3,299 / 825 | +87% (card added) |

After Merger correction f3c66959, every rule the shrink had dropped is
back. That correction required cutting duplication only, never rules. So
the Builder now saves 10.9%, not 15.3%. The Builder falls short of the 15%
target the second pass aimed for; the Reviewers do not.

## Caveats

- Card format after correction f3c66959:
  - Intent fields show their shape, read from the pydantic models: a choice
    `a|b`, an integer range `0-3`, a list `[{label tradeoffs},...]1+` (`1+`
    means it may not be empty) and a mapping `{str:str}`.
  - A refusal code with no audited clear (INFRA-544 `PENDING_CLEAR`) is
    starred.
  - A command without `--json` says so.
  - The Coordinator card is at the 40-line limit. So the Coordinator prose
    now names the CLI read `system-status`, which is on the card, instead
    of the `system_status` intent, and no card line was traded for it.
- The Coordinator's sqlite wording is back to base word for word. At base
  it is internally inconsistent: the operator-grant bullet allows "read row
  content read-only for diagnosis", while the safety rail allows only
  schema discovery. Reconciling the two is an operator decision, so this
  candidate leaves both as they were. `hermes-orchestrator.md`, which had no
  sqlite rule at base, now carries the stricter safety-rail wording.

- The live Coordinator runs the hermes runtime (`hermes-orchestrator.md`),
  not `claude-coordinator.md`. The latter pre-existed (INFRA-393/395) and is
  used only for a claude-code orchestrator. Running seats pick up the new
  prompts at their next generation or adoption.
- What was not cut, and why:
  - Security rails are kept in full: never merge or push from children, never
    push the integration branch directly, never hand-publish a pull request,
    confirm wording, correction binding, and the live-db rule.
  - Pinned sentences are kept whole where the test pins the whole sentence.
    These are the fif-2 reviewer-fix budget and INFRA-549 clauses, the
    direct-integration and aggregate-order sentences, the INFRA-404 queue
    clauses, the closing operating-model paragraph (INFRA-407), and the
    INFRA-558 target-issue / scratch-worktree sentence.
  - The Claude merger keeps its Ponytail PreToolUse gate description. It is
    the only statement of what the hook blocks, how `record` clears it and
    what is outside it. `test_review_gate` pins its limits sentence
    ("Nothing else is gated: ...") word for word.
  - The fif-2 attribution (pinned commit and SKILL.md sha256 hashes) is
    kept verbatim as a licence and provenance requirement.
  - The Claude merger keeps the advance-review (INFRA-383) and packet-fetch
    paragraphs. They are Claude-seat-only behaviour, and the card lists
    those commands but not when to use them.
- The INFRA-558 `artifact-dir` command is not on main, so the Builder line
  covers only `target-issue` and `scratch-worktree add`. Add `artifact-dir`
  to the registry once INFRA-558 lands.
- Contract fixes found while carding:
  - the Builder prose told the lead to pass `declared_count` where
    `ack_correction` takes `observed_count` (fixed);
  - the Reviewer prose's `ci-repair-merged` command lacked
    `--corrective-head`, which the generated card now shows.
- `test_merger_prompt::test_prompt_is_one_operational_paragraph` already
  asserted 3 paragraphs while the prompt had 5 at d8a640a4. It now counts the
  prose without the card and asserts 5.
