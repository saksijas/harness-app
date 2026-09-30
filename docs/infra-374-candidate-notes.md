# INFRA-374 — label Claude child workers with their issue and task

## What changed

One paragraph of durable Builder delegation guidance, plus the test that
pins it.

* `prompts/claude-lead.md:62-72` — new paragraph immediately after the
  delegation/packet paragraph (`…take the coupled decision yourself.`).
  The Agent call's short `description` (3-5 words) STARTS with
  `<issue number>-<task slug>` (`385-correction`, `430-critique`); its
  remaining words name the current activity; the long brief stays in the
  prompt. One issue per label; a batched child names its first issue plus
  `+n` (`393-neutrality +2`). Naming changes nothing else: same model,
  worktree custody, lifecycle, concurrency cap and `packet:<id>` marker,
  and no extra worker, session or pane. A running child is never
  restarted just to rename it.
* `tests/test_lead_prompt.py:103-112` — `test_child_labels_name_the_issue_and_task`
  pins those clauses the same way the file pins every other durable lead
  clause (wrap-insensitive, lowercased).

Placement is deliberate: outside the INFRA-407 operating-model block
(now `prompts/claude-lead.md:101-112`, pinned by
`tests/test_operating_model_prompts.py:31-45`) and outside the intake /
Stop-hook block (now `:182-207`) that the queued INFRA-421 lane rewrites.
The Builder role package is the prompt file resolved through
`SeatPackageBinder.bind_seat` and is content-addressed, so the new text
reaches every seat with no hash to update
(`tests/test_operating_model_prompts.py:114-147`).

## Where the label is visible

In the runtime's own Claude worker panel, which renders the Agent call's
`description`. That is the surface the issue names, and it needs no
Harness change.

It is deliberately NOT visible in Harness durable state, and that is by
design, not a missing passthrough:

* `lead_children` has no label/description column at all — see the
  current table definition,
  `src/hermes_orchestrator/migrations/0114_lead_child_reserved_executions.sql:15-35`
  (`session_id, child_id, execution, state, started_at, completed_at,
  tool_use_id, stop_observed`). Adding one would be a new migration plus
  writer and reader changes, not a one-line passthrough.
* The hook/stream boundary intentionally drops description text. The
  derived action summary "is only ever a sanitized path, `packet:<id>`,
  or a known transition/checkpoint name — never a command, prompt, or
  description, which can carry secrets or whole issue bodies"
  (`src/hermes_orchestrator/claude.py:108-111`), and the Agent branch of
  `_lead_actions` keeps only the packet marker: "the description and
  prompt are never kept" (`src/hermes_orchestrator/claude.py:410-413`).
  `ClaudeEvent` therefore carries `packet_id` and `model_tier` only
  (`src/hermes_orchestrator/claude.py:269-276`).

So no code was changed: there is no existing one-line passthrough to
complete, and completing one would mean relaxing a deliberate redaction
boundary.

## Deliberately not built

* No `lead_children` label column, migration, writer or reader.
* No change to the `claude.py` redaction boundary.
* No dashboard, registry or custom worker panel (the issue rules these
  out explicitly).
* No use of an agent-teams `name` parameter: the supported Agent call in
  this runtime exposes `description`/`subagent_type`/`prompt`/`model`/
  `isolation` and no `name`, and the issue warns that a teammate `name`
  can change an ordinary child into a teammate. `description` is the
  supported mechanism that preserves execution semantics.
* No restart of running workers to relabel them.

## Tests

`tests/test_lead_prompt.py` and `tests/test_operating_model_prompts.py`
in full: 36 passed.

`tests/test_merger_prompt.py::test_prompt_is_one_operational_paragraph`
fails on this base (`5 == 3` paragraphs in a merger prompt); it is
pre-existing and touches neither changed file.
