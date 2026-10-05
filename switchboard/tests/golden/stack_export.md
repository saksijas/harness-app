## Switchboard stack review: `acme/widgets` [#11](https://github.com/acme/widgets/pull/11) → [#12](https://github.com/acme/widgets/pull/12)

Snapshot `ss_1` taken `2026-10-05T10:01:00Z` on `3333333` (base `main`). Reviewed by Stack Reviewer (claude). Read-only: Switchboard posted nothing to GitHub.

> **Stale:** PR #12 head `2222222` → `9999999` after this review. Rerun before relying on these findings.

### PR [#11](https://github.com/acme/widgets/pull/11) — Step 1 (`1111111`, range `0000000`..`1111111`, 1 commit)

**No blocking findings.**

```text
Looks fine.
```

### PR [#12](https://github.com/acme/widgets/pull/12) — Step 2 (`2222222`, range `1111111`..`2222222`, 1 commit)

**Changes suggested**: 1 important.

```text
One issue.
See below.
```

- **Important** `src/app.py:41-58` in `2222222` — The handler drops the error.

<details><summary>Details</summary>

Evidence:

```text
line 41 swallows it
```

Acceptance:

```text
errors propagate
```

Correction:

```text
re-raise
```

Tests:

- test\_error\_propagates

</details>

### Cross-stack

**Changes suggested**: 1 critical.

```text
Schema drift.
```

- **Critical** PRs #11, #12 `lib/x y.py:7` — The two PRs disagree on the schema.

<details><summary>Details</summary>

Evidence:

```text
line 41 swallows it
```

Acceptance:

```text
errors propagate
```

Correction:

```text
re-raise
```

Tests:

- test\_error\_propagates

</details>

### Notes

- PR #12 — Consider a follow-up.
