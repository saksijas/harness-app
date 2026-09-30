# INFRA-428 slice C — Builder scratch under an owned, reclaimable root

Slice C of the decomposition in `docs/infra-428-diagnosis.md`, on top of
slice A (`b7bd1880`). It gives a lead a supported way to create a scratch
worktree under a root the harness owns, and makes that checkout an
ordinary cleanup candidate of the mechanism INFRA-386 already merged.

It adds **no table, no migration, no new claim and no new removal path.**

---

## The cost this removes

A Builder's scratch checkout is created by the agent's own
`git worktree add` under its Claude scratchpad
(`/private/tmp/.../scratchpad/wt*`). Two independent facts made it
invisible, both re-verified against this tree:

1. **It is outside every root the harness derives.** `src/` contains zero
   occurrences of `scratchpad`; every `git worktree add` in production
   goes through `git.py:992/1033/1051`, none of which accepts an
   agent-supplied path (diagnosis §4, "How they are created").
2. **Nothing nominates it.** `cli.py:_reclaim_untracked_worktrees`
   considers *only* the intersection of the paths a durable
   `worktree.cleanup_candidate` event names for the project
   (`cli.py:_cleanup_candidate_paths`) and the paths `git worktree list`
   registers. Before this slice the **only** producer of that event was
   `SubagentPackets._request_worktree_cleanup_in`
   (`subagent_packets.py:1845-1858`), for an accepted packet's non-lease
   worktree. A hand-made checkout journals nothing, so the sweep never
   looks at it.

The consequence, twice on 2026-09-21 and again on 2026-09-22:
`target-issue INFRA-479 --branch prep/infra-445-slice-d-exclude` failed
with a bare `git worktree failed with exit code 128` because a scratch
worktree held the branch, and cleared only when a human removed that
worktree by hand.

---

## What changed

### 1. `ProjectConfig.scratch_worktree_root` — `src/hermes_orchestrator/config.py`

A derived property, **not** a new configuration key:

```python
        if self.worktree_root is None:
            base = self.legacy_issue_worktree_root / f"{self.repo_path.name}-scratch"
        else:
            base = self.worktree_root.parent / "scratch"
        if not self.project_key:
            return base
        return base / self.project_key
```

The diagnosis's slice list said "`config.py` (consume A's `scratch_root`)",
but **slice A did not add a `scratch_root` key** — it added `project_key`
and re-shaped `issue_worktree_root`. Rather than add the key here, the
scratch root is derived from the same `worktree_root` slice A turned on:
the shared root's `worktrees` folder has a `scratch` sibling, and each
project owns its own folder under it, named by the same alias
`issue_worktree_root` uses. With the one line slice A's notes already tell
the operator to add —
`worktree_root: /Users/josystem/Work/harness/worktrees` — this derives
`/Users/josystem/Work/harness/scratch/agent-orchestration`, which is
exactly the layout the issue's Boundary asks for, with no second key to
configure, keep in sync across the host's **two** live registries, or
validate.

Scratch is a **sibling** of the project's issue folder, never nested in
it: a scratch checkout is not an issue lane and cannot hold that lane's
lease (`worktrees.validate_issue_worktree_lease` requires the path to
equal `dedicated_issue_path()`), so deriving it from `issue_worktree_root`
would suggest an ownership it can never have.

**The unconfigured case is every project on this host today.** Neither
live registry sets `worktree_root` (slice A §"Ship as a production
no-op"), so the derived root today is
`/Users/josystem/hermes-orchestrator-scratch/agent-orchestration` — beside
the legacy `hermes-orchestrator-issue-<ID>` lanes, in the same shape as
them. Configuring `worktree_root` later moves only *new* checkouts:
nothing durable stores this path, it is re-derived at every call.

**No new load-time refusal, and the bound that leaves.** The derived root
is disjoint from `repo_path` for every configuration except one exotic
shape — a `repo_path` that *is* the derived `<worktree_root>.parent/scratch`
directory, i.e. a primary checkout literally named `scratch` sitting beside
the shared worktrees root. Adding a validator for a configuration no host
has is exactly the new fail-closed state the operator rule says not to add;
and the consequence is bounded anyway, because a scratch checkout that
landed inside `repo_path` stays *sweepable* (the sweep's hard exclusions
protect `repo_path` itself, not paths under it). Recorded in the docstring,
in the same shape as slice A's bounded traversing-alias claim.

### 2. `scratch-worktree add|remove` — `src/hermes_orchestrator/cli.py`

`add --project P --name N --branch B [--start-point S] [--issue I]`:

* derives `<scratch root>/<name>` (`_scratch_worktree_path`);
* materializes it with the **existing** primitives — `worktree_add_branch`
  for a branch that exists locally, else `worktree_add_new_branch` from
  the *fetched* `origin/<integration branch>`, which is the same start
  point `prepare_issue_worktree` uses (never a stale local `main`);
* journals **one** `worktree.cleanup_candidate` event naming the path.

That event is the whole integration. From it onward the checkout is an
ordinary untracked cleanup candidate: `worktree-cleanup --report` reports
it `kind='scratch'` (`cli.py:_classify_worktree_kind` already produced
that label; it simply never had a nominated path to apply it to), and the
daemon's maintenance tick reclaims it once it is clean, unobligated and
contained in the integration branch.

Order is create-then-nominate, deliberately: nominating first would put a
durable event naming a path git never created into the candidate set
forever. The reverse failure — created, journal write fails — is exactly
the state a hand-made `git worktree add` leaves *today*, and the clearing
step is to rerun `scratch-worktree add`: the git call refuses a populated
path, so a rerun cannot double-create and re-attempts the nomination.

`remove --project P --name N` is the **supported clearing command** for
the fail-closed state the issue is about, and it is not redundant with the
sweep. The sweep's retention evidence is *contained in the integration
branch*; a Builder's prep branch is pushed long before it is merged, so
the sweep correctly defers `no_retention_evidence` and the branch stays
held for hours or days. `remove` accepts the evidence that is actually
correct for a scratch checkout — **the remote carries its commits** — and
otherwise refuses. It is bounded to paths under the project's scratch
root, applies the sweep's own hard exclusions
(`protected_worktree_paths` / `_untracked_sweep_excluded`, so it can never
remove `repo_path`, the lead cwd, the main working tree or anything under
the state dir), never uses `--force`, and journals the same
`worktree.untracked_reclaimed` event on the same
`worktree_untracked`/path aggregate the sweep writes.

**Every refusal names its clearing command**, per the operator rule:

| refusal | clearing step named in the message |
| --- | --- |
| name is not a plain path segment | pass a plain name |
| path already exists | pick another `--name`, or the exact `scratch-worktree remove` line |
| not a registered worktree | nothing to do |
| protected by rule *R* | move the work and remove by hand; it was created at the wrong path |
| dirty (`N` modified, `M` untracked) | commit and push, or discard, then rerun |
| remote does not carry HEAD | the exact `git -C <path> push origin <branch>` line, then rerun |

The last row is deliberately **one** refusal covering both "the branch is
behind the remote" and "the remote has no such branch at all" (the
ordinary case for a first prep branch, where `git fetch origin <branch>`
fails outright). Both have the same single clearing command, so they are
not two states.

There is no `list` subcommand: `worktree-cleanup --report` is already the
inventory, and it now classifies these rows.

### 3. `AggregateIntegrator(scratch_root=...)` — the unwired parameter

`aggregate_integration.py:211` has taken a `scratch_root` since INFRA-445
and `cli.py` was the **one** caller that never passed it, so
`aggregate-pr integrate` built its combined head in
`tempfile.mkdtemp(dir=None)` — the system temp dir, outside every root the
harness owns. Its two siblings already pass an owned root
(`IntegrationBranchOpener` and `AggregateExcluder`, both
`state_dir/integration-worktrees`). It is now wired to the project's
derived scratch root, and the integrator creates that root before
`mkdtemp` (which requires `dir` to exist) with the same one-liner
`AggregateExcluder._ensure` already uses.

---

## What this does NOT do

* **It does not make a scratch checkout "owned" in the `worktree_leases`
  sense, and cannot.** The diagnosis is right: a scratch checkout fails
  `validate_issue_worktree_lease` (the path must equal
  `dedicated_issue_path()`), so the achievable acceptance is *nominated
  and reclaimable*, which is what this delivers. The issue's wording
  ("visible in the harness's owned inventory") is satisfied by
  `worktree-cleanup --report`, which is that inventory.
* **It does not enforce anything.** A Builder that keeps running raw
  `git worktree add` under its scratchpad still produces an invisible
  checkout. Durable enforcement is out of reach while the Builder runs
  bash directly; this is the supported path, and slice D's named refusal
  (`git.py:743` discards stderr today) is the safety net that makes the
  remaining case diagnosable.
* **It moves nothing.** The four scratch checkouts live under
  `/private/tmp/.../scratchpad/` on 2026-09-22 hold
  `prep/infra-394-stage3`, `prep/infra-424`, `prep/infra-445-slice-a` and
  `prep/infra-445-slice-c` and belong to running children. They are
  untouched; they are retired by hand as their work finishes, never by a
  migration.
* **It is a production no-op until someone uses the command.** Like slice
  A, the acceptance evidence on the live host arrives with adoption, not
  with the merge.

---

## Tests

New, in `tests/test_config.py` (3):

* `test_a_configured_worktree_root_gives_the_project_an_owned_scratch_root`
  — the one configured line derives `Work/harness/scratch/<project>`, and
  the scratch root is a sibling of the issue root, not nested in it.
* `test_projects_sharing_one_repo_path_get_distinct_scratch_roots` — the
  same collision proof slice A wrote for issue lanes: the three projects
  this host registers against one `repo_path` get three scratch folders.
* `test_no_configured_root_keeps_the_scratch_root_beside_the_legacy_lanes`
  — the unconfigured case, which is every project today.

New, in `tests/test_cli.py` (3), through the real `main()` with a real
git repository:

* `test_scratch_worktree_add_lands_under_the_owned_root_and_is_nominated`
  — the checkout lands under the derived root, git registers it, exactly
  one `worktree.cleanup_candidate` event names it, and
  `worktree-cleanup --report` reports it `kind='scratch'`,
  `protected_reason=None`, `status='eligible'`.
* `test_scratch_worktree_add_refuses_a_name_that_escapes_the_owned_root`
  — the one guard, with nothing written.
* `test_scratch_worktree_refuses_for_an_unconfigured_project`.

These use their own two-line project config rather than
`tests/conftest.py`'s `configured_repo`, because that fixture registers
`repo_path` as the config root itself and therefore cannot carry a
`worktree_root` at all (every derived root would be inside `repo_path`
and `load_settings` refuses that). The layout the tests use is the one
slice A's rollout describes.

New, in `tests/integration/test_worktree_cleanup.py` (2), on real git with
a real bare remote and the real database:

* `test_scratch_worktree_is_owned_reclaimable_and_frees_its_branch` — the
  slice's acceptance in one test, in order: created under the owned root
  and nominated; classified `scratch` by the operator report; **the exact
  primitive `prepare_issue_worktree` calls (`worktree_add_branch`) fails
  while the checkout holds the branch**; the ordinary sweep defers
  `no_retention_evidence` and removes nothing (which is *why* `remove`
  exists); `remove` refuses while the work is local only; after the push
  it succeeds and journals `worktree.untracked_reclaimed`; and
  `worktree_add_branch` onto that branch then succeeds with the work
  intact — the issue's "does not block `target-issue` onto its branch
  once the branch is pushed", proven rather than asserted.
* `test_a_nominated_scratch_checkout_is_reclaimed_by_the_ordinary_sweep`
  — once the head reaches the integration branch, the **unmodified**
  INFRA-386 sweep reclaims it with no command at all. The hand-made
  checkout this replaces was never reclaimed because it was never
  nominated, not because the sweep could not do it.

---

## Correction to the brief

The brief says "the `scratch_root` wired to the configured per-project
root from slice A". Slice A shipped **no** `scratch_root`: its notes and
its diff add `project_key` and re-shape `issue_worktree_root` only. The
diagnosis had listed the key as optional for A ("and, if needed, a
`scratch_root` sibling key"). This slice therefore derives the scratch
root from A's `worktree_root` instead of consuming a key that does not
exist, which is also the smaller change — no second key in two live
registries, no second disjointness validation, and one configured line
still produces the `Work/harness/scratch/<project>` layout the issue
asks for.
