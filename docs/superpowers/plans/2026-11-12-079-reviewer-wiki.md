# 079 Reviewer wiki, stage 1: plan

Spec: [2026-11-12-079-reviewer-wiki-design.md](../specs/2026-11-12-079-reviewer-wiki-design.md). One builder, sequential tasks, one PR.

## Tasks

1. **Pages and refs** (`switchboard/src/switchboard/wiki/pages.py`, `refs.py`): frontmatter parse, sections, stub test, the source-ref pattern, secret / PII / suppression shapes. Pure.
2. **The gate** (`wiki/validate.py`, `wiki/store.py`): the eight checks over `(files, changed, before)` (pure); the git store: read HEAD (`ls-tree` + `cat-file --batch`), `init`, `commit` with the log entry, lock, commit or `stash --include-untracked`.
3. **Selection** (`wiki/select.py`): globs, keyword hits, entity names, scoring, the capped block; `for_review(...)` and `for_build(...)`, both never raising.
4. **077 reviewer** (`pr_review/config.py` `wiki`, `review.py`, `pipeline.py`, `prompts.py`; fenced `# 079`): select in `run_review`, pass the block through `run_pipeline` into `review_prompt`, `coverage_json.wiki`.
5. **Builder** (`config.py` `WikiSettings.builder`, `compose/agents.py` `prompt_for(wiki=...)`, `core/runs.py` both call sites; fenced `# 079`).
6. **CLI** (`wiki/cli.py`, registered in `cli.py`): `wiki init | check | commit -m | select`.
7. **Docs**: HOW-IT-WORKS §5w, followups README (079 section → Done line, follow-ups for upkeep, lint, Wiki tab).

## Tests (E2E first)

`switchboard/tests/e2e/test_079_reviewer_wiki.py`, artifact `079_reviewer_wiki.e2e.json`:

- **gate**: `wiki init`, a good page + index + `wiki commit` passes; then one bad change per check family (no source, a secret, a PII email, "do not flag", rewritten log, a path outside the layout, an index missing a page, a broken link, a kind in the wrong folder) is rejected, the tree is back at HEAD and the change is in `git stash list`; `wiki check` reports without touching the tree.
- **reviewer on**: 077 World with `wiki: true`, a committed page for the PR's paths plus an uncommitted edit, a page of another repo and a stub: the reviewer prompt holds exactly the committed page's Brief inside `<reviewer-wiki>`, a planted `</reviewer-wiki>` is neutralised, `coverage_json.wiki` names it.
- **reviewer off**: same wiki, flag off: no wiki text in the prompt, no `wiki` key in coverage.
- **builder on/off**: ComposeWorld with `wiki.builder` on: the build agent's first prompt carries the fenced block for a brief that names the keyword and a path; the review agent's does not; flag off: the prompt equals `prompt_for(..., wiki=None)`.
- **caps**: 8 matching pages → 5 injected, block ≤ 4,000 chars.

Unit tests only for the pure tables: glob and keyword matching, the citation pattern, the suppression and PII shapes (failure modes 7 and 8).

Existing suites that prove "off is byte-identical": `test_pr_review.py`, `test_080_review_postfilter.py`, `test_015_harness_port.py`, `test_agents_gh_compose.py` with their artifacts unchanged.

## Risks

- `core/runs.py` and `config.py` are shared modules: the touched tier is capped; the controller's `sb-test full` covers the rest.
- `pr_review/*.py` changes move 077's `code_hash`, so the release id changes once (as for 080). No artifact records it.
