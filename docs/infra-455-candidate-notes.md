# INFRA-455: Harness pull requests must be human-readable

Every pull request the Harness opens now reads like one a person wrote.
Nothing about how a publication is *identified* changed.

## The contract

`codex_queue.publication_content(event, manifest, narrative=None)` is
still one pure function: no journal, GitHub, git or database access
inside it (it logs the one branch that discards the readable body whole,
because a degradation nobody can observe is undetectable). It gained one
input, a `PublicationNarrative` — the readable facts about this
candidate, all of them optional — and returns the title and body as
before.

```
Title: <ISSUE>: <node issue title, else the first readable commit subject>

Body:  <ISSUE>: <linear url>            (one line per issue; bare id when no base)

       ## What changed
       - <commit subject, issue prefix stripped>   (oldest first, cap 30, "+N more commits")
       > <the first readable commit's body, trailers removed, quoted>

       ## Files
       - <manifest changed_files>                  (cap 30, "+N more files")

       ## Verification
       - <command>: <outcome>                      (cap 30, "+N more checks")

       <details><summary>Harness identity</summary>

       event: <event id>
       candidate: <full sha>
       base: <full sha>
       resubmission of candidate <reviewed sha> (correction <id>)   (resubmissions only)

       </details>
```

The single caller is `reviewer_delivery_preflight._publication_refusal`,
reached only from `claim_for_delivery` — which has **two production
entry points**, and enumerating the caller was not the same as
enumerating those:

1. `CodexQueueDelivery.deliver` / `ClaudeMergerDelivery.deliver`, both
   of which pass the narrator they were constructed with.
2. `PublishesPending.publish_pending` → the free
   `reviewer_delivery_preflight.publish_pending`, i.e. the INFRA-404
   publication-only walk (`MergerTurnService.publication_still_waits`,
   reached from `SeatReviewDriver._publication_first` and from the
   catch-up pass before the App Server opens). Since only one candidate
   pull request may be open at a time, **this is the steady-state
   publisher**: a slot frees and the walk publishes before any reviewer
   session opens. Title and body are never compared or overwritten on
   reuse (`github.py:1117-1123`), so whichever path publishes first
   fixes the body forever and a later `deliver` cannot repair it. The
   narrator is threaded through this path too; three tests pin it.

There is no third entry point: `claim_for_delivery` has exactly those
three call sites in `src/` (`codex_queue.py`, `claude_merger_delivery.py`
and the free `publish_pending`), `publication_content` has exactly one
caller and `PublicationPort.ensure` exactly one, `PublishesPending` has
exactly two subclasses, and `merge_flow.MergeFlow.publish_pending` /
`codex_merger`'s wrapper only delegate to the adapter's own method.
Verified by grep AND by execution, at both entry points.

The caller calls the optional `publication_narrator` inside one
`try`/`except Exception` — and now renders inside a `try` as well, with
`publication_content(event, manifest)` (the prior text) as the fallback.
The render was the one new step on the publication path that was not
guarded, and nothing on its caller chain
(`deliver_with_coordinator_actions` → `deliver_bounded()`) guards it
either, so a raise there would have escaped to the tick. Both guards are
`except Exception` deliberately — `CancelledError`, `KeyboardInterrupt`
and `SystemExit` are `BaseException` and still reach the tick that asked
for them, and a test pins that — and both log a warning naming what
degraded, for which event, in which project. Never a token, never a
credential path, never the body.

## Each input, its authoritative source, and its fallback

Every live count below is an observation of tables and a manifest
directory this system writes continuously, so each one drifts by the
hour and is dated rather than stated as a fact. The *shapes* are what
the code relies on; where a shape has to hold, it is enforced in code
and pinned by a test rather than asserted here.

| Input | Authoritative source | Confirmed live | Fallback |
| --- | --- | --- | --- |
| `issue_title` | `work_nodes.title` for the bound roadmap node (`project_key` + `issue_id`), restricted to rows with a non-empty title | column is `NOT NULL`; exactly one roadmap row has an empty title (`roadmap:ao-388`), and two `(project, issue)` pairs have TWO roadmap rows — INFRA-388 and INFRA-439 — so `ORDER BY node_id LIMIT 1` alone read the right title only by lexical luck; the query filters on `trim(title) <> ''` instead (read 2026-09-21: 627 roadmap rows, 1 empty title) | the first readable commit subject — the shape the issue specifies. Whitespace-only (SQLite's `trim()` is spaces only, so a tab-only title is caught in Python), absent, or another project's row all read as absent |
| `commits` | `git log --reverse --no-merges --max-count=120 base..candidate` in `ProjectConfig.repo_path` | the candidate is built in a worktree of that repository, so its objects are in that object store after the worktree is gone; verified against live candidate `e0ba153784ed` (6 commits) | `()` on **every** failure: not a repository, absent sha, non-sha argument (refused before an argv is built), shallow clone that cannot walk the range, `OSError`, timeout, any non-zero exit. No commits ⇒ the whole body is today's text |
| `verification` | `CandidateManifest.verification`, i.e. the manifest's `verification` array | `{command, outcome}` is **enforced**, not merely observed: `manifests._validate` requires a dict whose key set is exactly that, both non-empty strings, and every publication-path manifest arrives through it — never `suite: result`, which is what the issue text guessed. Rendered `- <command>: <outcome>` | section omitted when empty (a `FABLE_COMPLETE` manifest can have none); capped at 30 entries with `+N more checks` and each side at 200 characters, because `_validate` bounds neither the count nor the length |
| `changed_files` | `CandidateManifest.changed_files`, a plain path tuple | live maximum is 1459 entries (candidate `34082e615ad2`) | section omitted when empty; capped at 30 with `+N more files`, and each path rendered as exactly one bounded, fold-safe line — `_validate` permits a newline in a path and bounds no path's length |
| `correction_binding` | `CandidateManifest.correction_binding`, keys per `manifests._CORRECTION_BINDING_KEYS` | roughly a fifth of live manifests carry one (read 2026-09-21: 162 of 828); the binding's seven keys include `reviewedSha` and `correctionId` and **no prior event id**, so the reviewed candidate sha is what the folded block names | line omitted when the binding is absent or carries no `reviewedSha` |
| `issue_base_url` | `remote/views.py`'s existing rule, `f"{base.rstrip('/')}/{issue_id}"`, applied to a base *discovered* from this project's own `work_nodes.deliverable` — and used only when the project's rows name EXACTLY ONE workspace | every such row names the same workspace, `jo-solutions` (read 2026-09-21: 450 rows, both projects, full scan 7-8ms). A workspace is really per issue while this read is per project, so the agreement is enforced rather than assumed: two workspaces ⇒ a warning and no link line, not a link into a workspace the reader cannot open | no such row ⇒ the issue id is printed with no link. **No URL format is invented.** There is no Linear base URL column and no setting anywhere in the codebase (`views.py`'s `linear_base_url` argument is never wired), so a discovered base is the only honest source |

## Honest handling of the awkward cases

- **Not-prose subjects.** Merge commits never appear (`--no-merges` at
  the source). `fixup!`/`squash!`/`amend!`, `Merge branch|pull
  request|remote-tracking|commit`, a subject that is nothing but its own
  issue prefix, and the placeholders `wip`/`tmp`/`temp`/`todo`/`notes`
  are dropped from the list. If *every* subject is dropped, the body is
  today's text — a half-written body is worse than the one the operator
  already knows.
- **Doubled issue prefix.** Stripped exactly once, so
  `INFRA-455: INFRA-455: x` keeps the second one: that doubling is a
  fact about the commit, not noise.
- **A squash of forty commits.** 30 listed, then `+10 more commits`.
- **A very long subject.** Truncated at 120 characters with `...`;
  the title is bounded the same way.
- **Markdown or HTML in borrowed prose.** `<details>`, `</details>`,
  `<summary>`, `</summary>` **and `<!--`/`-->`** are neutralized to
  `&lt;…&gt;` wherever they appear in a subject, a commit body, a
  verification entry, a listed path or the discovered base URL. The
  comment markers matter as much as the fold tokens: under CommonMark —
  GitHub's renderer — an HTML block opened by `<!--` and never closed
  runs to the end of the document, so one bare `<!--` in a commit
  message would have rendered `## Files`, `## Verification` and the
  whole folded identity block as nothing. Nothing is dropped — the
  reader still sees the text.
- **Borrowed prose that forges a section.** The lead commit body is
  emitted as a Markdown blockquote, so a commit body carrying
  `## Verification`, `## Files` or an identity-shaped `candidate:` line
  cannot render those sections and that sha above the real ones. A
  heading inside a blockquote cannot forge a top-level section.
- **A body GitHub would refuse.** GitHub rejects a pull-request body
  over 65,536 characters; `pull_request_publication.ensure` catches that
  `GitHubError` and returns a retryable `publication_pending`, so an
  oversized body is not a crash but a publication that retries FOREVER
  with no clearing command and no operator-visible reason. Every
  component is bounded (above), and the joined body keeps a last-resort
  60,000 ceiling for an input no per-section bound covers —
  `linear_issues` is unbounded in count and renders one link line each.
  Above the ceiling the prior text publishes, with a warning saying so.
- **Trailer-only bodies.** `Co-Authored-By:`-style trailer lines are
  removed before the first commit's body is quoted; most candidates'
  first commit has nothing else, and then no body is quoted at all.
- **An enormous body.** Bounded at 4000 characters with `(truncated)`.

## Rendered example — live candidate `e0ba153784ed` (INFRA-432)

Read from the real manifest
`fable_ready-infra-432-e0ba153784ed-20260922T030139.json`, the real
`work_nodes.title`, and the real `git log` of
`39904b530f2c..e0ba153784ed` (6 commits):

**Title**

```
INFRA-432: Worktree cleanup must not reclaim a checkout a live process is using
```

**Body**

```
INFRA-432: https://linear.app/jo-solutions/issue/INFRA-432

## What changed

- defer worktree cleanup while a live process uses the checkout
- prove the live-process defer and record the rule
- the live-process check catches Exception, not BaseException, in one try
- type the candidates, skip our own pid, scan once per sweep
- a live-process defer names the kill and the rerun command
- notes record the MINOR fix and the rejected narrowing

## Files

- docs/infra-432-candidate-notes.md
- src/hermes_orchestrator/worktrees.py
- tests/test_worktrees.py

## Verification

- hermes-orchestrator candidate submit: deterministic submission of the bound lane's exact HEAD

<details><summary>Harness identity</summary>

event: fable_ready-infra-432-e0ba153784ed-20260922T030139
candidate: e0ba153784ed7fa8c7b2991a9d252922bdce8d61
base: 39904b530f2c0da6546913438f8ed4a66b28246c

</details>
```

For comparison, what that same candidate published before: title
`INFRA-432: candidate e0ba153784ed`, body `Automated candidate
submission for INFRA-432.` plus the three machine lines.

## Publication identity is untouched

Publication identity is `(project, repository, head_ref, head_sha,
base_ref)`. `publication_content` contributes none of those five: the
caller passes `repository`/`base_ref` from `publication_target`, and
`head_ref`/`head_sha` from the manifest, exactly as before. Nothing
anywhere parses a title or a body, and INFRA-381 already proves a
different body for the same identity is not a conflict (a resubmission
mints a fresh event id, which the body has always embedded, so every
publication already carried a different body).

Evidence: `git diff --numstat origin/main..HEAD -- tests/` shows **0
deleted lines** in every test file — `tests/test_pull_request_publication.py`,
`tests/test_candidate_queue_slot.py`, `tests/test_github.py`,
`tests/test_pull_request_response_classes.py` and `tests/test_cli.py` are
not modified at all, and the three test files that grew only had tests
appended.

## Deliberately not built

1. **No LLM-written summary.** Every line comes from a commit message,
   the manifest, or a work-graph row.
2. **No new manifest field.** The Builder writes nothing new; the
   manifest is read exactly as it is written today.
3. **No pull-request templates in the product repositories.**
4. **No change to the aggregate or CI-repair pull-request paths.**
   Verified by grep over `src/`: `publication_content` has exactly one
   caller (`reviewer_delivery_preflight._publication_refusal`),
   `PullRequestPublisher.ensure` has exactly that same one caller, and
   `GitHubClient.create_pull_request` has exactly one caller (inside the
   publisher). No other code path builds a pull-request title or body.

   An earlier draft of this note concluded from that "there was nothing
   else to change", which was literally true and operationally
   misleading — and is exactly what hid the blocker this candidate was
   sent back for. Counting the CALLERS of the one render site is not the
   same as counting the ENTRY POINTS that reach it: `claim_for_delivery`
   had two, and the second one (the INFRA-404 publication-only walk) is
   the one that publishes in the steady state. The rule this leaves
   behind: for a change on a path with one call site, walk the call
   graph UPWARD until every production caller is named, and prove each
   by execution rather than by reading. The entry points are enumerated
   in "The contract" above, and both are now pinned by tests.

Also deliberately not built: a `linear_base_url` setting. The base is
discovered from data the operator already wrote, and a project without
such a row simply gets no link line rather than a guessed URL.

## One bug the fixture-shaped version would have shipped

The first working version built the `git log --format` argument from the
literal NUL and RS characters. `subprocess` refuses an argv element
containing a NUL outright (`ValueError: embedded null byte`), and
`SubprocessGitRunner.run` translates only `OSError`/`TimeoutExpired`, so
that `ValueError` would have escaped to `read_commits`'s
`except Exception` and returned `()` on every production call — a
complete, permanent no-op that no in-process test double would have
shown. Confirmed by running the literal-NUL argv through the real
runner. It was caught by rendering the body against the real manifest
and the real repository, and
`tests/test_publication_narrative.py::test_commits_are_read_oldest_first_with_bodies`
is the regression: it now really does read a real repository through the
real `SubprocessGitRunner` (the first version used a hand-written runner
that called `subprocess.run` itself — it caught the bug, but the note
claiming the real class was not true), and one further test drives that
class's `OSError` -> `GitError` translation, which `read_commits`'s
docstring relies on and nothing had exercised.

And it is the reason every degraded read now logs. A degradation nobody
can observe is undetectable: this bug would have returned every pull
request to the pre-INFRA-455 text indefinitely, and no test, log,
counter or journal event would have said so. The same class of
regression (a relocated `repo_path` after INFRA-385, a pruned worktree
whose objects were GC'd, a rename of `work_nodes.title`) is still
waiting. Each of the reads, and each of the caller's two guards, now
names what degraded and why — never a token, never a credential path,
never the body.

## Re-verified after the review fixes

The rendered example above was re-rendered from the same real manifest,
the same `work_nodes` rows and the same `git log` after every fix in
this round, and it comes back byte for byte identical: the fold-safety,
bounding, quoting and query changes are all no-ops on real data and
change only the hostile and oversized cases.
