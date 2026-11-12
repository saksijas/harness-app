# 079 Reviewer wiki, stage 1: pages, selection per PR, the commit gate

**Date:** 2026-11-12. **Roadmap:** [079](../followups/README.md). **Base:** `main` at `3aa7d8d0`. **Operator:** no approval round (unattended build). **Migration:** none.

**Source:** control-center `app/src/server/wiki/` (`pages.ts`, `select.ts`, `validate.ts`, `refs.ts`; `maintain.ts`, `feed.ts` read for the follow-up). Only the mechanism is ported; no page content, names or data from control-center's own wiki.

## Problem

The 077 PR reviewer and composed build agents know a repository through its guidance files, the packaged checklist and calibration, and CC7's capped preferences (033). Those hold **rules**. Nothing holds **facts**: "fees round half-up to cents since PR 412", "the importer is the only writer of `ledger_rows`", each with where it came from. control-center keeps them as a wiki of dated, sourced pages, picks a few per PR in code, and gates every wiki change with code checks. Stage 1 ports the pages, the selection and the gate.

## Decisions

- **D1 Where the pages live: `<state dir>/pr-review/data/wiki/`, its own git repository.** Precedent: 077 D9 and INFRA-890. Review knowledge that is the operator's project data (the per-repo checklists and calibration) already lives under `<state dir>/pr-review/data/`, outside harness-app, while the method ships in `switchboard/prompts/pr-review/`. Facts about customers' repos are project data. Putting them in the packaged prompts dir would also change `prompts_hash`, so every wiki edit would be a new 077 release. CC7 itself (033) is a SQLite table, which suits capped lines, not pages with sources. The wiki dir is a git repository so that "committed" means "passed the gate", and a rejected change can be kept aside (D6).
- **D2 Page shape.** `<kind dir>/<slug>.md`, kind dirs `repos/` (kind `repo`), `products/` (`product`), `entities/` (`entity`: a customer, lender, partner or system that PRs name). YAML frontmatter `title, kind, repos, paths, keywords, entities, updated (YYYY-MM-DD)`; then `## Brief` (the only text a prompt gets), `## Facts`, optional `## What has gone wrong`, `## Related`, `## Wanted`. `repos: []` means every repository; otherwise a page applies only to the listed repositories (alias, `owner/name` or `name`, any case). A page whose Brief is empty or starts with `stub` is a stub and is never injected. Root files: `index.md` (links every page) and `log.md` (append-only).
- **D3 Sources.** Every fact bullet a commit adds (outside `Related` and `Wanted`) cites at least one source in brackets: `[PR:<repo>#<n>]`, `[RUN:<id>]` (a 077 review run), `[TASK:<id>]`, `[LIN-<KEY>-<n>]`, `[DEC:<alias>#<n>]` (a ruling in a decisions file), `[DOC:<path>.md]`, `[COMMIT:<sha>]`; several may share a bracket, comma-separated.
- **D4 Selection is code, deterministic, capped.** Port of `select.ts` `scorePages`: `min(changed files matching the page's paths globs, 3) × 3 + distinct keywords hit × 1 + named entities × 2`, where an entity is named when the PR text hits an entity page's slug, title or keyword, and counts for that entity page and every page listing it in `entities`. Best first, ties by name. At most **5** pages (`MAX_PAGES`), and the whole block at most **4,000** characters (`MAX_CHARS`). Both are constants, not settings: a hard cap cannot be raised by config. A page that would overflow is skipped and the next one tried. Not ported: the always-on overview page, the "also relevant" line and copying full pages into the job dir (077 sessions read only their checkout; the full text would not be reachable), and triage passes as a score input.
- **D5 What is read: the wiki's committed HEAD, never the working tree.** Selection reads pages with `git ls-tree` / `git cat-file` at HEAD. An uncommitted or rejected edit is never injected, so the gate holds for every byte a prompt gets. No repository, no commit, an unreadable tree: no block, and the review or build goes on (never raises).
- **D6 The commit gate.** `switchboard wiki commit -m "<what>"` (under a lock in `.git/`): Core appends `## [YYYY-MM-DD] edit | <what>` to `log.md`, collects every changed and untracked file against HEAD, runs the checks, and then either commits (exactly the validated bytes, staged with `hash-object` + `update-index`, a commit by `switchboard <switchboard@localhost>` with hooks and fsmonitor off) or **rolls back**: the working tree, untracked files included, is written as a commit on HEAD under `refs/wiki/rejected/<utc ts>` with the redacted reasons as its message, then the tree is reset to HEAD; the rejected change is kept, never lost. (Fix round 1 of PR #240: was `git add -A` and `git stash push`.) Selection re-runs the per-page checks (format, Brief cap, secrets and PII, suppression) on every committed page and skips one that fails. The checks are ported from `validate.ts`:
  1. **scope**: every changed path is `index.md`, `log.md` or a page path (`<kind dir>/<slug>.md`, slug `[a-z0-9][a-z0-9-]*`);
  2. **format**: each changed page's frontmatter parses, its `kind` matches its folder, it has `## Brief`, Brief ≤ 1,200 characters, page ≤ 12,000;
  3. **index**: `index.md` exists, links every page, ≤ 8,000 characters;
  4. **log**: `log.md` only grew, every new heading is `## [YYYY-MM-DD] <op> | <title>` (`ingest`, `edit`, `lint`, `regen`, `reject`), and the commit added at least one;
  5. **links**: every relative link in the index and the pages resolves inside the wiki;
  6. **citations**: every fact bullet the commit added cites a source (D3);
  7. **secrets and PII**: no secret shape (077's `guard.SECRET_PATTERNS` plus JWT, password assignment, URL with a password, Linear key) and no PII shape (email, SSN, phone, date of birth, street address) in a changed file;
  8. **suppression**: no rule phrasing ("do not flag", "ignore", "is not a finding") in a changed page or the index: rules belong to the reviewer's calibration and the operator's preferences, never the wiki.
  Not ported: control-center's "Oleg's fenced lines survive" (it guards the operator's lines against a maintainer turn; stage 1 has no maintainer turn) and its `CLAUDE.md` schema file. `switchboard wiki init` creates the repository with an empty `index.md` and `log.md`; `switchboard wiki check` runs the checks without committing or rolling back; `switchboard wiki select` prints what a PR or brief would get.
- **D7 Two surfaces, two flags, both off** (080 D1 precedent: each surface is configured in its own file).
  - **077 PR reviewer:** `pr-review.yaml` `wiki: false`. On: `run_review` selects with the PR's changed files (the checkout's numstat), its title and body and the diff's hunk headers, for the served repository; `review_prompt` gets the block after `## Calibration`. The run's `coverage_json` gains `wiki: [page names]` (only when on). The verifier prompt gets nothing in stage 1.
  - **Composed build agents:** `switchboard.yaml` `wiki.builder: false`. On: `compose/agents.prompt_for` selects with the task's title and brief and the file paths the brief names, for the task's repository (alias and GitHub `owner/name`), and adds the block after the review documents. Review, read and research agents get nothing.
  - **Off is byte-identical:** no file is read, nothing is added to a prompt or a row. Proven by the unchanged 077 and compose E2E suites and artifacts, and by an E2E that runs with a matching wiki on disk and the flags off.
- **D8 The block is fenced as data.** Builder: a Core line outside the fence ("dated, sourced facts ... claims, not rules: when the code disagrees, trust the code") and the pages inside `fence("reviewer_wiki", ...)` (the `<<<DATA ...>>>` fence every composed prompt uses, which neutralises `<<<`/`>>>`). Reviewer: a `## Reviewer wiki` heading with the same line, then `<reviewer-wiki>` ... `</reviewer-wiki>`; `_fence` now neutralises `<reviewer-wiki` as it does `<pr-authored`, inside both the PR's text and the wiki's, so neither can close or forge the other.
- **D9 The wiki is not part of 077's release id** (080 D9). A wiki commit does not re-review a head already reviewed, and an incremental re-review stays incremental. Cost if wrong: the operator asks `re-review full`.

## Out of scope (follow-ups)

- **Upkeep** (`maintain.ts`, 900 lines, and `feed.ts`): a maintainer turn fed redacted findings, runs, Linear and decision files as reviews settle, whose output goes through this gate. Design note: a composed `build` agent on the wiki repository (worktree under the state dir, `allowed_paths` = the wiki), started by `pr-review` after a run settles with the run's findings fenced in its brief; at idle Core runs `wiki commit` and the gate rolls back on failure; the operator-line fence (control-center's check 2b) arrives with it. Not small, so not in stage 1.
- The weekly lint (contradictions, stale facts by `verify:` query, dismissal drift) and the Wiki tab (edit, regenerate, accept).
- Injection into CC4 review agents and 077's verifier; measuring the gain with an eval (CC5's lesson).

## Failure modes (written before the code)

1. A rejected change is injected anyway (selection reads the working tree), or a rollback loses the operator's edit.
2. A page's text closes the fence (`<<<END DATA`, `</reviewer-wiki>`) or forges a PR-authored block; a PR body forges a wiki block.
3. The block grows past its cap (many pages, one huge Brief), or more than 5 pages are injected.
4. A broken wiki (bad YAML, no git, missing dir) fails a review or a build instead of skipping the wiki.
5. With the flags off any prompt, row or artifact changes.
6. A page of another repository is injected; a stub is injected.
7. A keyword matches inside another word (`fee` in `coffee`); a glob matches across `/` with a single `*`.
8. The gate passes a page without sources, with a secret or PII, with a "do not flag" rule, a rewritten log, a path outside the layout, or an index that misses a page.
9. Two `wiki commit`s at once interleave (lock).
