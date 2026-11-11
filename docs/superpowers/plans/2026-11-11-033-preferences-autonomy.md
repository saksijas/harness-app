# 033 Learn the operator's preferences, then earn autonomy: plan

**Spec:** `docs/superpowers/specs/2026-11-11-033-preferences-autonomy-design.md`. **Requirement:** learn from the operator's actions (signals), remember them (capped memory with provenance), re-rank proposals, propose eval-gated prompt changes, and earn per-category auto-start (off by default); no learned rule widens a permission or skips a gate.

Shared-file edits are fenced `# 033 Task <n>`. **Tests (brief: light):** focused unit tests in `switchboard/tests/test_033_*.py` for the new modules; the e2e scenario is named follow-up 033c.

## Ways it can fail (written before the code)

1. A line an agent or a PR wrote reaches a prompt outside a data fence, or loses its `untrusted` tag when the operator moves it.
2. A memory line (any provenance) asks to skip a gate or widen a permission and is stored, or a stored one is rendered.
3. Memory text reaches a policy, grant, approval or publish decision.
4. The memory grows past its cap; a refused write writes something.
5. A signal is joined by time instead of durable linkage (a task's PR outcome attributed to another finding).
6. Re-rank moves a kind on one decision as much as on ten; a kind with no history moves at all; the score leaves 1–5.
7. Autonomy: earned without 10 decided outcomes; a dismissal does not step it down; an auto-start feeds the rates it is earned from; it starts a `prompt`/`instructions`/grant/`prefs` finding, a task on a repo with `auto_approve_plan`, more than the weekly cap, or anything with `auto_start` off.
8. The same correction pattern is proposed twice, or a dismissed one comes back.

## Tasks

### Task 1: migration 45, config, the memory store and the guard
- `core/migrations.py`: migration 45: `improve_findings` rebuilt with `source` `prefs`; `operator_prefs`.
- `config.py` `ImproveSettings`: `prefs_enabled`, `prefs_max_chars` (6000), `auto_start` (False), `auto_start_window` (10), `auto_start_needed` (9), `auto_start_per_week` (2). `config.example/switchboard.yaml`.
- `improve/prefs_guard.py`: `widens(text)`.
- `improve/prefs_store.py`: `add_tx`, `upsert_core_tx` (by key), `append_inbox_tx`, `edit_tx`, `delete_tx`, `keep_tx`, `rows`, `total_chars`, `render` (trusted text, untrusted text).
- Tests: `test_033_prefs.py`: the guard (each class refused, ordinary lines kept), the cap refuses and writes nothing, the inbox drops oldest, an untrusted line stays untrusted after an operator edit, render fences untrusted lines and drops guarded ones; the import boundary.

### Task 2: signals, re-rank, the ladder
- `improve/signals.py`: `proposal_signals`, `digest_skips`, `pr_outcomes`, `operator_words`, `follow_up_fixes` (async, git), `collect`.
- `improve/rerank.py`: `kind_rates`, `score`, `ranked`.
- `improve/ladder.py`: `decisions`, `earned`, `rung`, `may_auto_start`.
- Tests: `test_033_signals.py` (each signal from rows, linkage by task id), `test_033_rerank.py` (math), `test_033_ladder.py` (9 of 10 earns, 8 does not, a dismissal steps down, an auto-start's cancel is a dismissal, each refusal).

### Task 3: the tick, prompts, Start, the digest
- `improve/prefs.py`: `refresh` (Patterns, Inbox), `propose_changes` (rung 3), `auto_start` (rung 4).
- `improve/schedule.py`: job `improve_prefs`.
- `improve/proposals.py`: `start_finding(..., by=)`; `upgrade_digest` ranks by score.
- `compose/agents.py` `prompt_for`: the preferences part for build and review agents. `security/rule_of_two.py`: the fence label.
- Tests: `test_033_prefs.py` pattern clustering and the prompt part.

### Task 4: the Improve page
- `web/improve_api.py`: `PrefOut`, `LadderOut`, `ProposalOut.score`; the prefs routes. `web-ui/openapi.json`, `web-ui/src/api/schema.d.ts`, `web-ui/src/pages/Improve.tsx`.

### Task 5: docs
- `HOW-IT-WORKS.md` (Improve, preferences), `docs/superpowers/followups/README.md` 033 status.

## Risks
See spec §9: squash-merge-only follow-up fixes (033a), Inbox folding (033b), the e2e scenario (033c), migration numbering.

```switchboard-tasks
- key: t1
  title: "033 Task 1: migration 45, config, memory store, guard"
  depends_on: []
- key: t2
  title: "033 Task 2: signals, re-rank, ladder"
  depends_on: [t1]
- key: t3
  title: "033 Task 3: the prefs tick, agent prompts, Start, digest ranking"
  depends_on: [t1, t2]
- key: t4
  title: "033 Task 4: the Improve page"
  depends_on: [t3]
- key: t5
  title: "033 Task 5: docs"
  depends_on: [t3, t4]
```
