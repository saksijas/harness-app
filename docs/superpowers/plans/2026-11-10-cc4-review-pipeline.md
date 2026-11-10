# CC4 Review pipeline Implementation Plan

**Goal:** a composed review agent's review gets Core's mechanics: triage in code, a required `checked` list, a same-session second pass, a post-filter and a forced third pass, behind `review.pipeline` (off).

**Architecture:** a pure table and filter plus Core glue in `compose/review_pipeline.py`. It is called from `RunManager._agent_workspace` (triage at run start), `agents.prompt_for` (the prompt section), `ComposeAgentHandler.handle_tool` (the passes, before 029's gate) and `ComposeAgentHandler.on_idle` (an unanswered pass). The verdict tool's new keys are checked in `worker_tools.review_keys`.

**Spec:** `docs/superpowers/specs/2026-11-10-cc4-review-pipeline-design.md`

## Global constraints

- Default `review.pipeline: false`. With it off, nothing changes but the tool accepting the new optional keys, and a finding's `plain` coming first.
- No model call, no migration. A pass never wakes the orchestrator: it is the verdict tool's answer.
- Fence edits to shared files with `# CC4 Task <n>`.

## Tasks

### Task 1: E2E world first (`tests/e2e/test_cc4_review_pipeline.py`)

Ways it can fail, written before the code:
1. triage misses a bucket, or the prompt lacks the items;
2. a draft finding from a defect in `checked` is lost;
3. the verdict is recorded (notebook or 055) before the second pass;
4. a low-confidence finding survives, or an unproven Critical stays Critical;
5. zero findings with unchecked items is accepted without a third pass, or a third pass loops;
6. an unanswered pass loses the verdict;
7. with the setting off, anything changes.

Scenarios (ComposeWorld, the fake runtimes, an artifact `cc4_review_pipeline`): triage and the prompt; the second pass then the filter; the forced third pass; the unanswered pass on idle; off = today. A 055-on scenario checks the GitHub review shows the filtered findings, plain first.

### Task 2: the pure parts (`compose/review_pipeline.py`)

`ITEMS`, `BUCKETS`, `triage(paths)`, `postfilter(findings)`, `drafts(...)`, `unreached(...)`, `VERSION`. Small isolation tests in `tests/test_cc4_review_pipeline.py`, with the failure list first.

### Task 3: setting and tool keys

`config.ReviewSettings.pipeline`; `worker_tools.review_keys` takes `checked` and the finding keys `plain`, `confidence` and `proven`; `_compose_spec` gets the schema. Tests: `tests/test_cc4_review_pipeline.py` (tool shape).

### Task 4: triage at run start and the prompt section

`review_pipeline.capture` in `core/runs.py` after `review_docs.capture`; `agents.prompt_for` adds `review_pipeline.prompt_part`.

### Task 5: the passes

`review_pipeline.on_verdict` → `Gate(bounce, body)` in `handle_tool`, before 029. `review_pipeline.on_review_idle` in `on_idle`. Admission check: a public `bounce_pending`.

### Task 6: docs

README CC4 status. HOW-IT-WORKS gets one paragraph if it has a review section.

## Tests to run

`uv run pytest tests/e2e/test_cc4_review_pipeline.py tests/test_cc4_review_pipeline.py`, then `uv run python -m switchboard.devtools.testsel touched`.
