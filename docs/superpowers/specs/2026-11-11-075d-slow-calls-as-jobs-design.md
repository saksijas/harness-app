# 075d: slow calls run as jobs (design note)

Part of 075 (#208, `2026-11-10-075-factory-ui-design.md`). Operator-approved scope, Phase 4 item D.

## What

1. Slow web API mutations answer `202 {job_id}` and run in the background as jobs. The page waits for the job, then shows the answer the inline call would have given.
2. Every mutation button in the dashboard (outside `DecisionCard` and the task card) shows that it is working and shows its error: one shared `useAction` hook.

## Why

A button that waits on `git push`, `gh` or a subprocess for seconds looks dead; a second click starts the call twice; a closed tab loses the answer.

## Measured first

`switchboard/scripts/time_mutations.py` on the E2E world (real daemon in-process, real git against a bare remote, fake gh, fake runtime; 12 calls each; ms):

| endpoint | p50 | p95 | converted |
| --- | --- | --- | --- |
| `POST /api/tasks` | 0.7 | 1.9 | no |
| `POST /api/jams` | 129.0 | 133.4 | no |
| `POST /api/jams/{id}/refresh` | 123.7 | 128.4 | yes (fetches the remote) |
| `POST /api/jams/{id}/outputs/{o}/publish` | 471.5 | 805.4 | yes (git push, gh) |
| `POST /api/jams/{id}/outputs/{o}/send` | 1.6 | 2.6 | no (a task and a message) |

No endpoint is over 2 s here, but the world has no network and no live crew; the rule also converts calls that go to a model, the network or a subprocess synchronously. By reading the handlers:

- `POST /api/crew/{action}`: runs the `crew` CLI as a subprocess (timeout 5 s, up to 60 s): converted.
- jam publish (git push, gh) and refresh (remote fetch): converted.
- `POST /api/admin/restart`: `Restarter.request_self` answers at once, and the restart ends the process, so a job would die with it: not converted.
- mcp-installs approve and retry: already hand the work to the installer (`kick`) and answer: not converted.
- helpers start and dismiss, improve findings start, `POST /tasks`, `/queue`: Core and engine calls on this host, no subprocess in the request: not converted.

Not measured here (no world builds them): admin restart, crew, mcp-installs, helpers, improve. Their rows in the script print `n/a`.

## Decisions

- **Flag.** `slow_calls_as_jobs` (default off). Off: the endpoints answer inline as before. The UI handles both answers, so the flag can flip without a UI release.
- **Table.** `jobs(id, kind, subject, status queued|running|done|failed, result_json, error, created_at, updated_at)`, migration 48. Another branch (077) also adds a migration: renumber at merge.
- **Runner.** `core.start_job(kind, subject, coro_factory)` (`core/job_store.py`): insert `queued`, `create_task`, set `running` and write `job.started`, then `done` or `failed` and `job.finished` (subject type `job`). The tasks are cancelled at shutdown (they fail with "cancelled"). Unknown event kinds are hidden steps, so the activity feed does not change.
- **Join.** An open job with the same kind and subject and a live task is returned instead of a second run. Subjects: crew `action`; publish `jam:output:version`; refresh `jam`.
- **Restart.** At startup, jobs still open become `failed` ("interrupted by restart").
- **Errors.** Pre-checks (404, 409 for crew off or no engine) stay inline. Inside the job an `HTTPException` is kept as `result {status, detail}` and `error` is its message, so the page raises the same `ApiError` (status, detail) the inline call raised: the publish dialogs for `findings` and `refused` work unchanged.
- **UI wait.** `api/jobs.ts`: `runJob` takes an `unwrap`ped answer; a `{job_id}` answer is awaited on the `job.finished` event (from `LiveEvents`) with a `GET /jobs/{id}` poll every 2 s as fallback.
- **`useAction`.** `lib/useAction.ts` wraps an async action: `run`, `pending`, `error`. `ActionButton` disables itself and sets `aria-busy` while pending (an optional `pendingLabel` swaps the label), and shows the error in a `role="alert"` line.
- **Sweep.** Most buttons already disabled on `isPending` and showed an error. The gaps found by script (a `.mutate` in an `onClick` with no pending guard) were: jam Archive and Unarchive (now `ActionButton`), chat session Archive and Unarchive, and the Improve preference Keep and Delete (now disabled while pending). `DecisionCard`, the task card, the confirm-then-mutate buttons with their own guards and forms were left as they were.

## Tests

- `tests/test_075d_jobs.py`: lifecycle and events, failure keeps status and detail, join in flight, restart recovery, shutdown cancels, `GET /jobs/{id}`, crew control inline (flag off) and as a job (flag on, success and a 503 failure).
- `tests/e2e/test_075d_jam_jobs.py`: jam publish (done, and refused with the 409 detail) and refresh as jobs.
- `web-ui`: `useAction.test.tsx`, `jobs.test.ts`, and the crew control button as a converted button.
