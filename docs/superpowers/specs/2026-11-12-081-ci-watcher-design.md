# 081 CI watcher: per-check buckets, saved failure logs, CircleCI holds

**Date:** 2026-11-12. **Roadmap:** [081](../followups/README.md#081--ci-watcher-with-saved-failure-logs-and-circleci-holds). **Base:** `main` at `c12f18ae` (080 #236 in). **Operator:** asleep, no approval round (rulings in the PR). **Migration:** 50 (controller ruling: 081 takes 50; #218 and #221 renumber above it): tables `ci_checks`, `ci_approvals`, `ci_watches`.

**Source:** control-center `app/src/server/ci/watcher.ts`, `ci/checks.ts`, `ci/links.ts`, `server/circleci.ts` (read only; no code, secret or customer data copied).

## Problem

017's PR watcher knows whether a PR's checks passed, failed or are pending, as one word per head and a list of `[name, bucket]`. When a check fails, the operator still has to open CircleCI or GitHub Actions, find the failing step and read its log, then paste what matters into "Send to builder". Holds that never finish (CircleCI approval jobs, preview rollups) keep the verdict `pending` forever, so a PR that is really green never says so. And a repo whose CI waits on a CircleCI approval hold waits for a person to press Approve on CircleCI.

## What exists, what 081 adds

| Area | What exists (017, 028, 071) | What 081 adds |
| --- | --- | --- |
| Poll loop | `prwatch/poller.py`: `pr_watch` job every 60 s, one pass per due watch; reads before writes; errors back off and park; Re-watch un-parks; "Check now" (`POST /pr-watches/{id}/check`) | A CI step after a successful pass (`prwatch/ci_watch.after_pass`), OFF unless `pr_watch.ci.enabled`. No new loop, no new timer, the same lock |
| Check read | `gh_reads.pr_checks`: `name,bucket,workflow`, all + `--required`; `classify_checks` → `pending/passed/failed/none` | One more allowlisted read when CI is on: `name,state,bucket,link,description,startedAt,completedAt,workflow` (`gh_reads.pr_check_details`). The 017 read is unchanged |
| Verdict | Judged by required checks, else all | The repo's `ci.ignore_checks` are dropped before `classify_checks` (017's verdict, its notices and the CI state). Empty list = unchanged |
| Per-check state | `pr_watches.checks_json` (`[[name, bucket]]` of the judged set) | `ci_checks` rows per (watch, head, check): bucket, kind, ignored, hold, approved, flips, gone, the saved log |
| Failure info | 028 classifies a *validation command* against the base (`helpers/failure_class.py`); its failing-test-id extraction is reused for the log's summary line | The failing step's log of each red check, fetched once per (head, check, run start), redacted, capped, saved as `ci/<sha7>-<check>.log` |
| Fix | "Send to builder" (`prwatch/fixup.py`) sends open comments and failing check *names* | The fix brief also carries the saved logs' last lines, inside the same untrusted fence. A started fix on red checks moves the CI state to `ci_fixing` |
| Merge | 071's merge lane waits on GitHub's `mergeStateStatus` and required checks | Unchanged. A hold 081 approves turns GitHub's check green; the lane sees that like any other check |
| CircleCI | Nothing | `prwatch/circleci.py`: the v1.1 job log, the v2 workflow jobs, pipeline revision and approve. Approval holds approved for a repo that lists them in `ci.approve_holds`, head-guarded |
| UI | `PrRow` on the task page: state, check counts, Re-watch, Stop, Merge | A CI table under the PR row: each check with icon + word, its log tail, Poll now and Re-watch |

## Rules this keeps

- **GitHub reads stay read-only and allowlisted.** Both new `gh` calls go through `gh_reads.check_argv`. `gh` stderr never reaches a row, a log or the operator.
- **The CircleCI token is never logged.** It is a credential reference (keychain or env, 077's `CredentialRef`), resolved at the moment of a call, sent only to `circleci.com`, never to a log's signed URL, and redacted out of anything saved. Errors carry a fixed phrase and the HTTP status only.
- **Logs are untrusted.** A saved log is redacted (`activity.redact`, plus the token value itself), capped, and reaches a builder only inside the PR review fence.
- **One press, one head.** A hold is approved only for the head the pass read, and only when CircleCI's pipeline for that workflow is that same commit.
- **Ships OFF.** `pr_watch.ci.enabled: false`, and a repo's `ci.approve_holds` is empty by default.

## Failure modes (written before the code)

1. **A log URL is 404 or expired** (CircleCI's `output_url` is a signed S3 link that expires; an old job's build is gone). → The row says "The log is no longer available (HTTP 404)". It is not retried at that head and run. It never counts as a watch error.
2. **A huge log** (100 MB of test output). → Read as a stream; the tail is kept up to `log_cap_bytes` (default 256 KiB), and reading stops at `log_max_bytes` (8 MiB). The file says how much was dropped. Memory never holds more than the cap plus one chunk.
3. **A check renamed mid-run** (a matrix name or workflow edit between pushes, or the same name re-run). → Rows are keyed by name at a head. A name the latest read no longer has is kept as `gone` with its log, shown "No longer reported". The new name is a new row and gets its own log.
4. **A flapping check** (fail, pass, fail at one head: a re-run). → Each fail↔pass change at the same head adds one to `flips`. A log is fetched once per (head, name, `startedAt`): a re-run that fails again gets its fresh log; the same run read twice does not refetch. Two or more flips show a "Flaky" badge. The 017 `checks_failed:<head7>` notice stays once per head.
5. **CircleCI is down, slow or answers 401/403.** → Typed `CircleError(kind)`: `auth`, `not_found`, `down`, `timeout`, `junk`, `no_token`. A log fetch is retried on the next passes up to `LOG_TRIES` (3) for `down`/`timeout`/`junk`; `auth`/`no_token`/`not_found` stop at once. The row shows the fixed phrase. The watch's own error count and parking are never touched by CircleCI: GitHub's read is what decides those.
6. **Approving a hold on a head that moved.** → Three guards, all must hold: (a) the hold row is from this pass's read at `head`; (b) the workflow's pipeline `vcs.revision` (`GET /workflow/{id}` → `GET /pipeline/{id}`) equals `head`; (c) a fresh `pr view` just before the POST still reads `head`. Any mismatch records `head_moved`, approves nothing, and the next pass (new head) starts over.
7. **Approving twice.** → `ci_approvals` has a partial unique index on (watch, head, hold) for successful approvals, written in the same transaction as the decision; a hold already approved at that head is skipped. A failed approve is retried at most `APPROVE_TRIES` (3) per (head, hold), then recorded `failed`.
8. **A hold the repo did not list** (a "Reset DB" or "Deploy prod" approval). → Only exact base names in the repo's `ci.approve_holds` are approved. Nothing else is ever POSTed.
9. **A secret in a log** (a token echoed by a failing step). → `activity.redact` runs on the saved text (and the CircleCI token value is replaced) before anything is written. The UI reads only the saved file.
10. **A log path escape** (a check named `../../x`). → The file name is `<sha7>-<slug>-<hash6>.log`, the slug `[a-z0-9-]{1,60}`; the log endpoint reads only the path stored in the row, and only under the watch's CI dir.
11. **The CI read fails** (gh error, rate limit). → The CI step is skipped for this pass: the 017 pass already succeeded, and its error and rate-limit handling stay the only ones. Nothing in `ci_checks` changes.
12. **The watcher is switched off mid-run, or the watch stops.** → `after_pass` checks the switch and that the watch is still `watching` inside its write transaction; a stopped watch's rows stay for the record.

## Decisions

**D1. Settings.** `pr_watch.ci` (switchboard.yaml): `enabled: false`; `log_cap_bytes: 262144`; `log_max_bytes: 8388608`; `log_tail_lines: 40` (the lines shown and sent to a builder); `circleci_token: {keychain: switchboard-circleci/token}` (or `{env: NAME}`). Per repo (`repos.yaml`), `ci: {ignore_checks: [], approve_holds: []}`; names are matched on the base name (`ci/circleci: A/B` → `B`) or the full name. A repo is found by its `github` slug.

**D2. The CI step** (`ci_watch.after_pass`, called from `poller._poll` after `_record` returned `ok`, fenced `# 081`). With CI on: read the check details; build rows (`ci_checks.rows_of`: base, bucket, kind, ignored, hold, approved); write them in one transaction (upsert at `head`, mark missing ones `gone`, count flips); set the CI state; then fetch the logs of red checks and approve listed holds, each with its own small transaction afterwards. The CircleCI and log reads happen after the rows commit, so a slow CircleCI never holds a write.

**D3. Kinds** (from the link, CC's measured shapes): `action` (`github.com/.../actions/runs/<run>`), `job` (`circleci.com/gh/<o>/<r>/<n>`), `rollup` (`app.circleci.com/workflow/<uuid>`), `hold` (`circleci.com/workflow-run/<uuid>` with "on hold"/"approved" in the description), else `other`. A rollup's log is fetched only when no job row of its own is red (the rollup log is its first failed job's).

**D4. CI state** (`ci_watches`, one row per watch, none until CI ran; its own table so `pr_watches` rows and the P2 artifacts that dump them stay as they were): `ci_watching` (pending, none, or red with no fix running), `ci_fixing` (red at this head and a fix task of this watch started on it: set by `fixup.start_fixup`), `ci_green` (no non-ignored check failing or pending, at least one passed). A new head always goes back to `ci_watching`. The roadmap names two states; `ci_green` is the third so the table can say "CI green" without re-deriving it. Ruling R3.

**D5. The saved log.** Path `<state>/tasks/<task_id>/ci/<sha7>-<slug>-<hash6>.log` (the slug is the name's words without CircleCI's prefix; the 6 hex of its sha1 keep `build/test` and `deploy/test` apart) (a manual watch: `<state>/pr-watches/<watch_id>/ci/`). Content: one header line (check, head, step, exit code, link), then the redacted tail. Sources: a CircleCI job → v1.1 build → the first failed action's `output_url` (fetched without the token; https only) → its messages; a GitHub Action → `gh run view <run> --repo <slug> --log-failed` (allowlisted); a rollup → v2 workflow jobs → the first failed job → as a job. The row keeps `log_path`, `log_bytes`, `log_step`, `log_note` (fixed phrase on failure), `log_key` (`startedAt` of the run logged) and `log_tries`.

**D6. Holds.** Opt-in per repo (`ci.approve_holds`), and only with CI on and a token. For each pending, not-yet-approved hold row whose base name is listed: v2 workflow jobs → the approval job of that name; `blocked` (upstream not done) → ask next pass; `on_hold` → guards (failure mode 6) → `POST /workflow/{id}/approve/{approval_request_id}`. Each decision is a `ci_approvals` row (`ok`, `status`: `approved`, `head_moved`, `not_on_hold`, `no_workflow_link`, `failed`) and an event `pr_watch.ci_approved` / `pr_watch.ci_approve_refused`.

**D7. Poll now and Re-watch.** Poll now is 017's "Check now" (`POST /pr-watches/{id}/check`), which runs the CI step too. Re-watch (`POST /pr-watches/{id}/ci/rewatch`): the head's log keys, log tries and approve errors are cleared, `ci_state` goes back to `ci_watching`, a parked watch is un-parked (017's `rewatch_tx`), and one pass runs. It is the operator's "look again from scratch" after fixing a token or a CircleCI outage.

**D8. Fix brief.** `fixup.review_text` gets the saved logs' last `log_tail_lines` lines per failing check, inside the existing tail share of the cap (a quarter, now a third with logs) and the same `PR_REVIEW_LABEL` fence. After a fix starts with failed checks, `ci_state = ci_fixing`.

**D9. Surfaces.** `GET /api/pr-watches/{id}/ci` → `{enabled, state, head_sha, rows[{name, base, bucket, kind, ignored, hold, approved, flips, gone, log {step, note, bytes, tail[]}, link}], approvals[]}`; `GET /api/pr-watches/{id}/ci/log?name=` → the saved file (text/plain); `POST /api/pr-watches/{id}/ci/rewatch`. The task page's PR stage shows `CiTable` under `PrRow` when CI is on: a table (Check, Status, Log, Link), icon plus word per status, Poll now and Re-watch (secondary buttons, 44 px), the log tail in a `<details>`.

## Not changed

017's poll order, parking, deadline, notices (other than `ignore_checks` filtering), 071's merge lane, 028's validation classification. No agent gets a CircleCI tool or the token.

## Limits and follow-ups

- No auto "Send to builder" on red CI: the operator presses it (it now carries the logs). A follow-up can do it on a switch.
- No pending timeout (CC parks after `pending_timeout_min`): 017's deadline and no-CI notice stay the limits.
- GitHub Actions logs come from `gh run view --log-failed` whole (gh has no stream); the cap applies after.
- Only `gh/` CircleCI projects (GitHub-hosted).
