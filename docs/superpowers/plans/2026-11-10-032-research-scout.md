# 032 Research Scout: plan

**Spec:** `docs/superpowers/specs/2026-11-10-032-research-scout-design.md`. **Requirement:** weekly studies of similar projects (four sources), rated proposals on the Improve queue, a Friday Upgrade digest; research and propose only.

Shared-file edits are fenced `# 032 Task <n>`. E2E first: every task's scenario lives in `switchboard/tests/e2e/test_032_research_scout.py` (world: `p5a_harness.ImproveWorld` plus a fake cloner and a fake GitHub search at the boundary), artifact `tests/e2e/artifacts/032_research_scout.e2e.json`.

## Ways it can fail (written before the code)

1. A hostile README or page steers the study: a proposal arrives approved, starts a task, or the answer reaches the orchestrator, Telegram or a snapshot.
2. The study run reads outside its sandbox (`~/.ssh`, the daemon's state dir, a symlink planted in the clone), or a grant, yolo, skip permissions or full access widens it, or it asks the operator anything.
3. The repo study holds a network or write tool; the web study holds a file tool.
4. The clone runs the project's hooks, follows a symlink, uses the operator's git credentials, or is not https.
5. A study starts on Friday–Sunday, outside the spare window, over the weekly cap, or twice; a cap-stopped queue is lost instead of carried over.
6. The same link is queued twice; an already studied project is rediscovered; an old report never gets its follow-up.
7. An invalid rating/effort/risk is stored; an evidence link points outside the cloned project or is not https; a model-written link is shown as a link.
8. The digest is sent twice in a week, on a day other than Friday, with no proposal, or unranked.
9. The report draft drops the report or shows it outside its fence; a cut answer makes a draft.
10. Start loses the draft brief, the landing place or the links, or puts them outside the `finding` fence.

## Tasks

### Task 1: config, migration, the study store
- `config.py` (`ImproveSettings`): `max_usd_per_week` default 20.0; `study_enabled`, `study_max_usd` (5.0), `study_max_minutes` (45), `study_followup_days` (60), `study_discover_max` (3), `study_queries`. `config.example/switchboard.yaml`, `core/config_changes.py` if it lists keys.
- `core/migrations.py`: migration 44, `improve_studies` (id, url, kind, source, state, task_id, sha, report, prev_report, reason, created_at, updated_at, started_at, studied_at; a partial unique index on url while `queued`/`studying`).
- `improve/study_store.py`: `queue_tx`, `claim_tx` (queued → studying with task id, compare-and-set), `finish_tx`, `for_task`, `pending`, `rows`, `studied_urls`.
- Tests: the e2e scenario "queue": refusals write nothing, a duplicate is `already queued`, the API and the orchestrator tool make the same row. Fallout: `test_p5a_scout` pins `max_usd_per_week == 5.0` (now 20).

### Task 2: sources
- `improve/study.py`: `queue(core, url, source)`, `normalise(url)`, `reported(config)` (report `**Source:**` headers with their dates), `discover(core, config, search, now)` (weekly, skips studied), `follow_ups(core, config, now)`.
- `improve/study.py` `GhSearch`: `gh api search/repositories?q=<query>&sort=stars&per_page=10 --jq` through `core.github.gh_json` (fake in tests).
- Orchestrator tool `queue_study` (user wake only): `orchestrator/tools.py`, `orchestrator/policy.py`, `orchestrator/prompt.py`, the pins that list the tools.
- API `POST /api/improve/studies`, `GET /api/improve` gains `studies`.
- Tests: e2e "sources": discovery queues at most 3 unstudied repos once a week and skips a repo named in a report header; a report older than 60 days gets a follow-up with its path; a non-GitHub https link is a web study.

### Task 3: the study run
- `improve/study.py`: `prepare` (sandbox, `Cloner` with the hardened argv, the Switchboard copies), `build_prompt`, `run_study` (Mon–Thu, gate, one at a time, a Scout-persona `plan` task pinned to the account), `collect` (finished or overdue: spend, parse, proposals, draft report, sandbox removed), `run_budget`.
- `core/runs.py`: a study task's workspace is its sandbox (no worktree); its spec carries `study=True`, the study profile, the study budget, and no skip permissions, full access or gh.
- `runtimes/base.py` `RunSpec.study`; `runtimes/claude.py` passes it to `decide`; `runtimes/policy.py` the study rule first; `runtimes/tool_profiles.py` `STUDY_REPO_TOOLS`, `STUDY_WEB_TOOLS`.
- `improve/schedule.py`: the `improve_study` job; `improve/scout.py` `run_budget` defers to the study's.
- Tests: e2e "hostile study": the spec's tools and cwd, policy denies outside the sandbox (a planted symlink too) and under a grant and skip permissions, nothing asked, no wake, proposals `new`, the draft fenced, sandbox gone; "gates": Friday, cap, pending Scout start nothing; a capped week carries the queue over; "clone": the argv is hardened, a failed clone fails the study with no run.

### Task 4: proposals, Start, the Friday digest, the Improve page
- `improve/study.py` `parse_proposals` (validation, Core-made evidence links); `improve/store.py` `proposals`; `improve/proposals.py` `_finding_block` (brief, lands, links), `upgrade_digest`; `attention.py` `improve.upgrade`.
- `web/improve_api.py` `FindingOut.proposal`, `StudyOut`; `openapi.json`, `web-ui/src/api/schema.d.ts`; `web-ui/src/pages/Improve.tsx` (stars, effort, risk, fit, why, lands, links as text, brief; the studies list and "Study a link"), `Improve.test.tsx`.
- Tests: e2e "proposals and digest": invalid fields dropped, links Core-made, Start's fence carries brief/lands/links, the digest once on Friday, ranked, none without proposals; vitest for the page.

### Task 5: docs
- `HOW-IT-WORKS.md` 4d (Research Scout), `docs/superpowers/followups/README.md` 032 status, `docs/superpowers/research/README.md` (studies land as reports).

## Risks
See spec §9: the UTC Mon–Thu window and the spare-quota rule, migration numbering, the probe follow-up 032a, gh login for discovery.

```switchboard-tasks
- key: t1
  title: "032 Task 1: config, migration 44, the study store"
  depends_on: []
- key: t2
  title: "032 Task 2: sources (chat tool, Improve box, discovery, follow-ups)"
  depends_on: [t1]
- key: t3
  title: "032 Task 3: the study run (sandbox, clone, policy, job)"
  depends_on: [t1]
- key: t4
  title: "032 Task 4: proposals, Start, Friday digest, Improve page"
  depends_on: [t3]
- key: t5
  title: "032 Task 5: docs"
  depends_on: [t2, t3, t4]
```
