# 072 E2E proof stage with annotated screenshots

**Date:** 2026-11-11. **Roadmap:** 072 (on 058's app databases). **Operator:** build it, no approval round. **Migration:** none.

## Problem

A reviewed PR has passed its reviewers, who read the code and run its checks. Nobody has run the app on that branch and looked at the change. Today the operator opens the preview by hand, or merges without looking. The roadmap asks for an "E2E" button on a reviewed PR. An agent runs the PR branch on a fresh app DB (058), walks only the change in a browser, and takes numbered, PII-masked screenshots. Then:
- `confirmed`: one PR comment with the images, stored on an orphan `e2e-evidence` branch (GitHub has no API for comment attachments);
- `not_confirmed`: back to the builder with the evidence;
- `blocked`: the reason on the card.
A suspected defect is checked against the last release on a baseline slot.

## Decisions

**D1. The reviewed PR is a PR watch.** A composed task that finishes with `finish(pr)` has passed its reviewers, and Core starts a PR watch for it (`prwatch`). The watch already carries the PR's head, base, branch and state, and its card already has "Send to builder" (the fix-up). The E2E button goes on that card and is a watch action (`POST /api/pr-watches/{id}/e2e`), next to `fix`. A watch counts as reviewed when its task is a composed task finished with outcome `pr`.

**D2. Config** (`repos.yaml`, per repo, operator only):

```yaml
e2e:
  baseline_branch: production   # optional: the GitHub branch at the last release
  baseline_label: v1_4_0        # optional: the pinned 058 template of that release
  evidence_branch: e2e-evidence # default
```

`e2e` needs `app_db` (058): config load refuses one without the other. `baseline_branch` and `baseline_label` go together or not at all. Without them, a suspected defect goes straight to the builder, with a note that no baseline slot is configured.

**D3. The E2E run is its own task, not a composed agent.** The watched PR's task is closed (`done`), so no composed agent can start on it (`agents.spawn` refuses a finished task). The run is a Core-started manual code task (`E2E: PR #N`, mode `code`, `workflow manual`) with its own card, run, port block and worktree. Its link to the PR is the event `e2e.run` on the E2E task: `{watch_id, slug, number, role, head_sha, base_sha, of, label}`. `role` is `proof` or `baseline`. `of` is the proof task that a baseline run checks. No new table: the task row, its runs and these events say everything (see Recurring defects: new durable state only when nothing existing derives the signal).

**D4. Start** (`e2e_proof.start(watch_id, by)`). Each refusal is `E2eRefused`, writes nothing, and names what clears it:
- the watch is unknown (404); it has no task; its task is not a composed task finished with `pr` (not reviewed);
- the PR is not open, or its head is not known yet ("Check now");
- the repo has no `e2e` (add `e2e:` to `repos.yaml`), or no ready current template (`switchboard appdb refresh <alias>`), or the current template was restored from a dump instead of seeded (058 D12: the walk only ever sees the repo's seed fixtures);
- the PR's fix-up is running (its head is about to move);
- an E2E run of the watch is open (wait for it, or stop task X);
- no GitHub login;
- the head Core fetches from GitHub (`gitops.fetch_target` into `refs/switchboard/e2e/`) is not the watched head ("wait for the next poll, or Check now").

The base is fetched the same way, so the agent can diff exactly `base_sha..head_sha`. Then one transaction re-checks that no E2E run of the watch is open, inserts the task and writes `e2e.run`, so two presses never start two runs. Then `RunManager.start_task`. If the start fails, the task is closed `cancelled` and the outcome is `blocked` ("could not start").

**D5. Its workspace and DB** (`RunManager._start`, a fenced branch beside the jam's): a worktree at `head_sha` on `sb/<task>` (`worktrees.ensure_worktree_at`) and the task's port block. Not the repo's copy-list: those are the operator's local env files, and the database they name (jo-loans': a prod copy) must never reach a walk. Then `app_db.create(task, baseline=label, seeded_only=True)`: a proof run copies the current template, a baseline run copies `baseline_label`; both must be seeded templates (058 D12), so a dump-restored one is refused and the run is `blocked: no app DB`. A baseline slot whose template is not seeded starts no baseline run (the defect goes to the builder). A new task always gets a new DB, so the walk never sees data a builder changed. A failed create is 058's `app_db.failed` event. Core turns the verdict into `blocked: no app DB` when the task has no ready DB row. The run is not refused, so its card shows what happened.

**D6. The brief** is the task's body, written by Core. Its parts:
- The PR, the head and the diff command.
- `$SB_DB_NAME`, its URL (`app_db.PgClient.url`, no password), the rule to point every database URL of the app at exactly it and never at a database named in a `.env` file or notes, and the ports.
- "Run the app; walk only what the diff changes, in a headless browser."
- Screenshots `.switchboard/e2e/NN-<slug>.png`: numbered from 01, at most 20, PNG, at most 5 MB each. Each image shows its step number and marks the element it is about.
- PII masked before every shot: names, emails, phone numbers, addresses, ID, account and card numbers, dates of birth (Playwright `mask` or a CSS blur).
- The verdict file `.switchboard/e2e/verdict.json`.
- "Never ask the operator, never push, never commit the screenshots."
A baseline run's brief adds the proof run's defect report in a fence (`proof_defect`), because an agent wrote it.

The verdict file:

```json
{"verdict": "confirmed" | "not_confirmed" | "blocked"          (proof)
            | "reproduced" | "not_reproduced" | "blocked",       (baseline)
 "summary": "...", "reason": "... (blocked)",
 "shots": [{"file": "01-login.png", "caption": "..."}],
 "defect": {"summary": "...", "steps": "..."} | null,
 "pii_masked": true}
```

**D7. The verdict** is read when the E2E run's turn ends (`RunManager.turn_finished`, a fenced branch like the jam's: no run_idle wake, no plan notice). `e2e_proof.on_turn` checks the file. It is untrusted:
- at most 64 KB, a regular file under `.switchboard/e2e/` (no symlink, opened `O_NOFOLLOW`);
- the verdict is one of the role's words;
- shots are named `NN-<slug>.png`, numbered 1..k with no gap, at most 20, each a regular file that is a plain PNG (`png_problem`, review I1: the signature, IHDR first, every chunk's length and CRC, only IHDR, PLTE, IDAT, IEND, tRNS, gAMA, sRGB, cHRM and pHYs, at least one IDAT, nothing after IEND; so no tEXt, zTXt, iTXt or eXIf can carry text or data out), at most 5 MB each and 40 MB in all;
- captions and texts are cut (200 and 2000 characters).

A missing or bad file is `blocked` with Core's reason (`no verdict file`, `bad verdict: shots`, ...), never the file's text. `confirmed` and `not_confirmed` need at least one shot and `pii_masked: true`; otherwise they are `blocked` ("screenshots not marked PII-masked"). `not_confirmed` needs `defect`.

**D8. Evidence**: Core's own commit on the evidence branch. The shots of a `confirmed`, `not_confirmed` or baseline verdict are committed as `<watch number>/<e2e task id>/NN-<slug>.png`, plus a `README.md` with the captions. The commit is built in a private index (as `docs_pr.make_commit` does), on the fetched tip of `e2e-evidence`, or as an orphan commit when the branch does not exist yet. It is pushed with `gitops.push_sha`: fast-forward only, never forced, never the default branch. A push that fails is reconciled with `ls_remote`. A lost race is fetched again and retried once. The images are links into that commit: `https://github.com/<slug>/blob/<commit>/<path>?raw=true`, which GitHub renders for anyone who can read the repo. A push that still fails makes the outcome `blocked` ("evidence not published"). The agent's worktree is never pushed.

**D9. Outcomes**. The event `e2e.outcome` on the watch records `{task_id, outcome, reason, evidence_commit, comment_id, fix_task_id, fix_error}`, once per proof run (compare-and-set: none yet for that task):
- **proof `confirmed`**: one PR comment by Core (`review_gh.gh.issue_comment`) with the summary and the numbered images. Every agent word is escaped (`e2e_proof.plain`: markdown and HTML characters escaped, one line, cut), so an agent cannot add a link, an image or a mention. The comment carries the marker `<!-- switchboard:e2e task=<id> -->`. A comment that fails is outcome `confirmed` with `comment: failed` on the card.
- **proof `not_confirmed`**: with a baseline slot (D2), a baseline run starts at the fetched tip of `baseline_branch` on the `baseline_label` DB, briefed with the defect. Without one, the run goes to the builder.
- **baseline `reproduced`**: outcome `pre_existing`. The defect is on the last release too, so this PR did not cause it. Nothing goes to the builder; the card says so.
- **baseline `not_reproduced` or `blocked`**: the run goes to the builder, with the baseline's result in the note.
- **To the builder**: `prwatch.fixup.start_fixup(watch, evidence=...)`, the existing "Send to builder" path (a composed fix task on the PR's own branch). Its brief carries the evidence, fenced (`proof_evidence`): the summary, the defect, and the image links. With `evidence`, no open comment is needed. Every other fix-up refusal holds (PR not open, head moved, a fix-up running). Outcome `not_confirmed` with `fix_task_id`, or with `fix_error` and the refusal's text when it was refused ("press Send to builder").
- **`blocked`**: outcome `blocked`, with Core's reason or the agent's escaped reason, on the card.

Then the E2E task closes `done`, by Core. Closing drops its DB (058) and its worktree, and frees its ports. A baseline run's task closes the same way.

**D10. The card** (`PrWatchOut.e2e`, None when the repo has no `e2e`): `{state, text, task_id, head_sha, evidence_url, fix_task_id, can_start, why_not}`. `state` is one of `none`, `running`, `checking_baseline`, `confirmed`, `not_confirmed`, `pre_existing`, `blocked`. It is derived from the latest proof run's events and its task. An E2E task that closed, or whose run failed or stopped, without a verdict shows `blocked` ("the E2E run ended without a verdict", "the E2E run failed"). `can_start` and `why_not` come from the same check as the start (one shared check, `e2e_proof.refusal`), minus the GitHub fetch. The UI (`PrWatchList`) shows an **E2E** button (disabled with `why_not` as its title) and the state line.

## Not changed

- 058's interface and `create_on_start` (the E2E run calls `create` itself).
- Composed agents, their ceilings and tools.
- The fix-up's rules other than D9's `evidence` (comments still go through it as before).
- Telegram (the card and the PR comment are the surfaces; a `pw:` button is a follow-up).
- CI config.

## Follow-ups (named, not built)

- **072a**: a Telegram `pw:e2e` button.
- **072b**: Core-side pixel checks of the PII masking (today the agent declares `pii_masked`, D7).
- **072c**: retrying a failed evidence push or PR comment without a new walk.
- **072d** (review I3): a per-run database login that can reach only the run's own DB (`CREATE ROLE ... LOGIN` with `CONNECT` on `<SB_DB_NAME>` alone, dropped with the DB), so the walk cannot open any other database on the server even if it ignores the brief.

## Risks

- **PII.** The data is the repo's seed fixtures only (the operator's decision of 2026-11-11 on #218; D4, D5): no prod or staging copy, and no dump-restored template, can reach a walk. Masking stays as a second line; it is the agent's work, and Core can only require the declaration. The evidence branch is readable by everyone who can read the repo. The operator turns E2E on per repo (D2).
- **The browser.** The agent needs a browser and the app's own tooling (Playwright) in its sandbox, on loopback ports. If the app cannot start there, the run says `blocked` (D9).
- **Size.** The evidence branch grows by at most 40 MB per run. Pruning it is the operator's job.
- **Shared files.** `runs.py`, `config.py`, `prwatch/fixup.py`, `prwatch_api.py`, `app.py` and `PrWatchList.tsx` get fenced edits (`# 072`).
