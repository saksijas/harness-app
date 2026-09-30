# INFRA-605: the PR2 rehearsal manifest

`config/rehearsals/pr2.yaml` declares PR2's 38-phase preview-hydrate
chain for `tools rehearse plan`. It was lifted from PR2's
`packages/database/scripts/incremental-rehearsal/phase-keys.ts` at
`origin/polysizer-refactor-2` 665c2e6ef6: phase names, order and
commands come from the `db:hydrate-preview` script, and each phase's
`inputs.tree` is the closure PR2's `cli.ts keys --json` printed for it.

What differs from PR2's own keys:

- `packages/database/prisma/migrations` is not in any closure. It is the
  append-only set `prisma_migrations`, owned by `restore-stage` only, so a
  new migration extends a milestone (resume applies the tail) instead of
  invalidating it.
- `prisma/schema.prisma` and `prisma.config.ts` are not in the envelope
  or in any early phase's inputs; they are `companions` of
  `prisma_migrations`. Every new migration edits `schema.prisma`, so
  keying all phases on it would turn the migration tail back into a full
  run. But the phases after `restore-stage` import the Prisma client
  generated from them, so milestones do depend on them: a schema edit
  with no new migration (a
  renamed field or relation) would pass a resume from a late milestone
  and fail a full run at the first phase that uses the field. So the
  set records their digest with its entries (a last `(companions)`
  pseudo-entry, never part of the prefix): a companion change that
  arrives with a new migration extends the milestone like any tail
  (`prisma_migrations.then` regenerates the client before the next
  phase), and a companion change alone matches no milestone that
  recorded the set, which is every milestone, so the run starts from the
  base. The final phase's own closure keys them as well (lifted from
  PR2), so neither can report `green_current`.

  The trade kept: a migration together with an unrelated schema edit
  still resumes past the client-generating phase, and the phases it skips
  ran against the old client. That is the same trade the append-only
  tail makes for the migration itself; a phase whose code changes with
  the schema moves its own key.
- Closures are collapsed to directories (a directory wholly in the
  closure, or anything nested four or more levels). That over-includes; it
  costs replay time, never a stale milestone.
- The per-phase `pnpm-lock.yaml` slice is not lifted; the whole lockfile
  and the two shell scripts PR2 keys by `chain-key` block are hashed whole
  in the envelope.
- `hooks.generate-client` regenerates the Prisma client once before the
  first executed phase of a resume taken past
  `skip-eligibility-cutover-before-schema` (PR2's
  `CLIENT_GENERATING_PHASE`). The phase declares it with
  `after: [generate-client]`; a phase naming an undeclared hook is refused
  at load. Without it a resumed run executes against a stale client.

Pinned milestones follow phases 1, 5, 10, 15, 18, 22, 27 and 31; the
store namespace is `jo_pr2h`, the connection comes from `DATABASE_URL`,
and the budget is 60 GiB total, 40 GiB free, last 4 kept. To re-lift after
PR2 adds or reorders phases, re-run `cli.ts keys --json` on the new head
and regenerate the file; `tests/test_rehearsal_manifest_pr2.py` pins the
phase order.

The manifest is enabled per project with a `rehearsal:` key (see the
commented example in `config/projects.example.yaml`); nothing in live
config uses it yet.

## Where the manifest lives

The manifest stays in this harness repo, not in PR2, until PR2 takes
ownership of it. Once PR2 owns it, it should live beside `phase-keys.ts`,
so that a change to the phases and a change to the manifest land in the
same commit. Until then, a PR2 phase change needs a matching re-lift here.
That was the open question in the INFRA-605 critique (F12). The answer is
to keep it here for now.
