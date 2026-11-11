# 016 salvage (Phase 4): implementation plan

> For agentic workers: test first, light checks (`uv run sb-test touched`), no full suite.

**Spec:** [2026-11-11-016-salvage-reviews-builders-design.md](../specs/2026-11-11-016-salvage-reviews-builders-design.md). **Migration:** none.

## Task 1: the full-suite permit and evidence (D1, D2)

Files: `devtools/testsel.py` (`full_permit`, `clean_state`, `record_evidence`, `passed_at`, `full(..., rerun)`, `--rerun`), `switchboard/README.md` (the full tier). Test: `tests/e2e/test_full_permit.py` (artifact `full_permit.e2e.json`): first pass recorded, same tree reused, `--rerun`, dirty, narrowed, red twice, a waiter that reuses the holder's pass. Neighbour: `tests/e2e/test_touched_select.py`.

## Task 2: PR body hygiene (D4)

Files: `workflow/plain_text.py` (new), `compose/publish.py` (`open_pr`). Test: `tests/e2e/test_016_pr_hygiene.py` (artifact `pr_hygiene.e2e.json`): the rules, idempotence, and the body on the fake GitHub after the orchestrator's `open_pr`. Neighbour: `tests/e2e/test_compose_publish.py`.

## Task 3: the host pressure gate (D3)

Files: `core/host_pressure.py` (new: sample, hysteresis, level per Core), `config.py` (`HostPressureSettings`), `core/capacity.py` (`has_global_slot` red; `background`), `core/runs.py` (`global_slot_free(background=)`), `improve/scout.py`, `improve/study.py`, `jobs/spare_quota.py` (background), `compose/plan_run.py` (`room` reason), `workflow/engine.py` (wait reason), `app.py` (sample on the tick). Test: `tests/e2e/test_016_host_pressure.py`: off by default; a scripted sample turns red and a queued task does not start, a running one is not stopped; yellow holds the scout but not a task; relaxes only after `calm_samples`; one event per change. Neighbours: `test_capacity`, `test_013_plan_run`.

## Task 4: the README

`docs/superpowers/followups/README.md`: the 016 salvage table marks each row built or skipped, and names follow-up 016s-a.

```switchboard-tasks
- key: permit
  title: Full-suite permit and evidence reuse
  brief: Task 1 of this plan.
  depends_on: []
- key: hygiene
  title: PR body hygiene
  brief: Task 2 of this plan.
  depends_on: []
- key: pressure
  title: Host pressure gate
  brief: Task 3 of this plan.
  depends_on: []
- key: readme
  title: Mark the 016 salvage rows
  brief: Task 4 of this plan.
  depends_on: [permit, hygiene, pressure]
```
