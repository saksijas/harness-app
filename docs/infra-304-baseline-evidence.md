# INFRA-304: durable baseline evidence on the verification-receipt path

This is a **separate outcome** from the role-contract documentation and
prompt delivery of INFRA-304 (see `docs/infra-304-contract-delivery.md`).
That outcome delivers the written rule; this one implements the durable
behavior the rule describes, so a replacement worker can resolve a
baseline it did not itself produce. The two are reported separately and
are measured separately: prose is not measured baseline reuse.

The rule this implements is `docs/review-contract.md` section 6.

## Where the evidence lives

On the **existing** verification-receipt path. There is no second store
and no baseline cache.

- `verification_receipts` already carries the runner's own measurements:
  `command`, `tree_hash`, `candidate_sha`, `dirty_patch_hash`,
  `dependency_hash`, `runner_fingerprint`, `exit_code`, `test_counts`,
  `output_hash` and the runner's `signature` over all of them.
- The facts a baseline additionally needs are persisted as the JSON
  payload of **one event on that same receipt aggregate**
  (`verification_receipt.baseline_evidence`, `aggregate_type`
  `verification_receipt`, `aggregate_id` the receipt id): the exact base
  sha the run executed on, the test selection, each failure's signature,
  the raw counts including skips, the changed paths, and — for a
  candidate — the comparison against its matching baseline.

**No migration was required.** The receipt row's columns are unchanged;
the evidence document rides the existing append-only event payload, and
`schema_migrations` is untouched (this branch stays at 0110).

The document is signed with the same runner-held key as the receipt
(`evidence_signature`, an hmac over the canonical document), and a
document is only ever read back when that signature recomputes **and**
the receipt it hangs off still attests. A hand-inserted or hand-edited
event payload resolves to nothing at all, exactly as a forged receipt row
does.

## What a recorded baseline carries

Producer: `Verifier.run_verified(..., baseline=BaselineRun(...))`
(`src/hermes_orchestrator/verifier.py`).

| Fact | Source |
| --- | --- |
| Base sha the run executed on | `git rev-parse HEAD`, measured by the runner. For a `candidate` role, the declared base must resolve and be an ancestor of the candidate commit. |
| Candidate identity | The receipt's own `candidate_sha`. It is part of how a stored comparison is *found*, not only part of what it says. |
| Command and test selection | The receipt's normalized command; the selection as given, order significant. |
| Environment fingerprint | The receipt's own `dependency_hash` (uv.lock + pyproject bytes) and `runner_fingerprint` (runner version, interpreter, platform), plus the evidence document's own `environment_fingerprint`: the resolved interpreter path and the exact `PYTHONPATH`, `PYTHONHASHSEED` and `HERMES_*` / `PYTEST_*` values the runner passed to the subprocess. |
| Failure signatures | Parsed from the run's own captured output: test id, the module/path that id names, and the assertion or error text. |
| Raw counts | passed / failed / errored / skipped (plus xfailed / xpassed when reported), alongside the receipt's own attested `test_counts`. |
| Changed paths | `git diff --name-only <base> HEAD` plus anything uncommitted — measured, never caller-supplied. |
| Candidate comparison | New, resolved and unchanged failures plus changed signatures, computed from the stored signatures. |

Only the role, the selection and (for a candidate) the declared base sha
come from the caller. Everything the evidence attests is measured by the
runner, and a declaration that does not match what the runner measures is
refused **before the command runs** — no run, no receipt, no evidence.

## The bounded lookup a replacement worker calls

Service: `Verifier.baseline_lookup(...)`. CLI:

```
hermes-orchestrator verification baseline \
    --base <sha> --command <text> [--selection ...] \
    [--candidate <sha>] [--case <test id>] [--cwd <path>] --json
```

It returns the matching baseline's raw counts and its failure signatures
**only** when the base sha, the command, the test selection, the
dependency hash and the runner fingerprint all match exactly. Any
mismatch returns `no_matching_baseline` naming the field that differed
(`mismatch_field`), never a nearest-neighbour baseline. The read is
bounded: the newest few evidence documents for one exact base sha,
resolved through the events index on the receipt aggregate.

`--candidate` is what binds the **comparison** half of the answer to an
identity. The lookup returns the comparison stored for that exact
candidate sha against that exact baseline receipt, and nothing else:

- Without `--candidate` only the baseline evidence comes back — counts
  and signatures, `candidate: null`, `reuse: evidence_only`. "The newest
  candidate recorded against this baseline" is not an answer about the
  candidate under review, so it is never given as one.
- With `--candidate`, a candidate that recorded no comparison against
  this baseline resolves to `candidate: null` and
  `investigation_required` / `no_candidate_comparison` — never to
  another candidate's `reusable`.

This is the correction Sol's review `ce7bed08` required: two candidates
sharing one base, command, selection and environment used to overwrite
the meaning of the bounded read, because the candidate document was
selected by baseline receipt id alone and the newest won.

Exit 0 means evidence was found and reuse is not refused. Exit 1 means
there is no match, or a rule below refuses reuse.

## Match and invalidation rules

Applied in this fixed order, so a refusal always names exactly one
reason:

1. `changed_environment` — the candidate's dependency hash, runner
   fingerprint **or execution-environment fingerprint** differs from the
   baseline's. The last of those is the `environment_fingerprint`
   described above: an identical command under a different `PYTHONPATH`,
   `PYTHONHASHSEED`, `HERMES_*` / `PYTEST_*` value or interpreter is a
   different measurement, and the fingerprint is computed from those
   values themselves — a caller-supplied label for an environment is
   never accepted as proof of one. The lookup applies this rule too: a
   baseline found for a worker whose own environment differs refuses as
   `changed_environment` instead of being answered from.
2. `new_failure` — the candidate carries a failure the baseline does not.
3. `changed_signature` — the same test id fails with different assertion
   or error text. The same id is not the same failure.
4. `touched_behavior` — the candidate changed the failing test's own
   file, **or** the dependency/impact evidence links that failing test to
   a changed production path.
5. `relevance_unproven` — a baseline failure that neither rule 4 clause
   could resolve because there is no dependency evidence for that test at
   all. Unproven relevance is not disproven relevance, so it fails toward
   investigation.

Rules 4 and 5 read the dependency/impact evidence
`impact_testing` **already** records — testmon's own
`test_execution` / `test_execution_file_fp` / `file_fp` rows, exposed
read-only as `impact_testing.coverage_dependencies` — which say which
source files each recorded test node was fingerprinted against. No new
store, no new measurement, no migration.

Rule 4 previously inferred the link from file *names*: equality,
directory containment, or an identical file name. Sol's review `ce7bed08`
named the concrete diagnostic — `_paths_intersect("src/service.py",
"tests/test_service.py")` is `False`, so changing production behavior a
failing test exercises read as reusable. An identical file name is
neither necessary (`src/service.py` and `tests/test_service.py` share
none) nor sufficient (two unrelated `__init__.py` files do), so it is
gone; the question is answered from coverage evidence instead.

A candidate that changed no paths at all raises no relevance question and
so is subject to neither rule: there is no production change whose
relevance could be in doubt.

Any of them refuses reuse with `investigation_required` and the named
reason. Only when none holds is the comparison `reusable`.

A case the baseline never executed is reported `unknown` — never
`passing` and never `pre_existing_failure`. A baseline failure reads as
`pre_existing_failure` only while the whole comparison is reusable.

## This is evidence, never a skip list

Nothing here produces a skip list, an xfail list or a deselection
argument, and nothing consumes one. The output is the recorded result of
a run that actually happened, so a reviewer can see which failures
pre-date a candidate and which do not. Carrying a failure remains a human
judgement made against that evidence.

## Tests

- `tests/test_verifier.py` — recording, the replacement-worker exact
  match, each invalidation rule, the unknown case, mismatch reporting,
  replay, tampering, and fail-closed base declarations. For correction
  `ce7bed08`: two candidates against one baseline with opposite reuse
  outcomes, each resolving only its own comparison after the worker is
  recreated and regardless of which was journaled last; a baseline
  failure in `tests/test_service.py` against a change to the exercised
  `src/service.py` with no test edit, refused as `touched_behavior` when
  the impact evidence links them and as `relevance_unproven` when no such
  evidence exists; and otherwise identical baseline/candidate runs under
  different execution-environment values, refused as
  `changed_environment` both in the recorded comparison and in a
  replacement worker's lookup.
- `tests/test_cli.py` (`-k verification`) — the read verb through
  `main`: an exact match for a named candidate, a refused selection, an
  unexecuted case, and `--candidate` binding the comparison to one
  identity.
