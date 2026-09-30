# Packet boundaries: fail-closed settle/accept (INFRA-256)

Canonical terms: a "packet" below is the canonical Slice; "Harness" and
"a lead" are the current-code names for Core's daemon and the canonical
Builder Role occupying a Seat, respectively. `PacketRefused` is the
canonical Result's `refused` disposition (Section 6). Every CLI command,
table name, and event type below keeps its current name verbatim. See
`docs/superpowers/specs/2026-09-08-harness-canonical-contract.md` Section 5
(lifecycle: Slice) and Section 6 (Result).

## The incident

Packet `9ef6e64a` returned `completed` while its worktree also carried a
modification to `tests/test_config.py`, a path outside that packet's
`allowed_files_json`. `SubagentPackets._measure` only ever hashed the paths
named in `allowed_files` -- it iterated `allowed_files`, not the worktree --
so `returned_blobs_json` recorded a clean-looking snapshot of exactly the
allowed file and said nothing about the extra one. Harness read that snapshot
and saw nothing wrong. The violation was caught only because a human later
ran `git status` by hand.

## The rule

`settle(outcome="completed")` and `accept()` each independently derive the
worktree's **complete** changed-path set and compare it against
`allowed_files_json` before doing anything else. Neither call trusts the
other's prior measurement, and neither ever narrows its view to
`allowed_files` before comparing -- that narrowing is exactly what let the
incident's extra file hide.

* **`settle`**: any changed path outside `allowed_files` refuses the
  `reserved -> returned` transition. The packet stays `reserved`
  (`returned_blobs_json` stays `NULL`), and one durable
  `subagent_packet.boundary_violation` event is journaled in the same
  transaction as the refusal, before the refusal is raised.
* **`accept`**: re-derives the changed-path set again (never trusts the
  `returned_blobs_json` stored at settlement as a filter). Refuses the
  `returned -> accepted` transition when either:
  * a changed path now lies outside `allowed_files` (an out-of-claim edit
    landed, or was only now discoverable, after the packet returned) -- one
    more `subagent_packet.boundary_violation` event is journaled, or
  * every changed path is allowed, but the live sha256 of the
    changed-and-allowed intersection no longer matches what was recorded at
    settlement (the worktree moved after return -- a further edit or a
    revert). No boundary event for this case; it is not an out-of-claim
    path, just a stale snapshot.

Both refusals leave the packet's row completely untouched (zero fold) apart
from the one journaled event on the boundary-violation path. Allowed-only
change sets -- including the empty change set, a child that touched
nothing -- settle and accept exactly as before.

`returned_blobs_json` is always derived from `changed_paths(worktree) &
allowed_files`, sha256 per file, `"absent"` for a path that no longer
exists. It is never computed by iterating `allowed_files` directly, so it
can never again be read as "nothing else could have changed here" -- it is
a snapshot of what the reader actually saw change, filtered to what was
allowed, not a filtered echo of the allow-list itself.

A reader failure (the changed-path reader raising `OSError` or
`subprocess.CalledProcessError`, or the blob measurer raising `OSError`)
refuses the transition exactly like today's unreadable-worktree path: no
event, no write, the packet stays where it was.

## The exact commands

The default changed-path reader (`hermes_orchestrator.subagent_packets.
git_changed_paths`, wired in as `SubagentPackets`'s default `changed_paths`
constructor argument, and independently injectable/overridable there) runs
exactly one command against the packet's worktree:

```
git -C <worktree> status --porcelain=v1 -z --untracked-files=all
```

Porcelain v1 already reports both the staged (index-vs-HEAD) and unstaged
(worktree-vs-index) dimensions through its two-character status code, so no
second `git diff` invocation is needed -- one command sees staged and
unstaged modifications, staged and unstaged deletions, staged and untracked
adds, and staged renames, all at once. `-z` NUL-terminates every record so
paths with spaces or unusual characters parse unambiguously. A renamed or
copied record (`R`/`C` in the status code) is followed by exactly one extra
NUL-terminated record: the old path. The reader adds both the new and the
old name to the changed-path set for a rename, so a subagent that renames an
out-of-claim file cannot hide it under either name.

A worktree path that is not currently a directory measures as **no
changes** (`frozenset()`) -- the same "nothing there to account for"
convention `_measure`'s file-level reader already applies to one missing
file, extended to a whole missing worktree (this is deliberately weaker
than the file-level policy for permission errors: it exists mainly so
`changed_paths` behaves for a genuinely absent worktree the way a missing
file already does, rather than turning a merely-nonexistent path into a
hard operational failure). Any other git failure -- not a git repository,
the `git` binary missing, a real permissions problem -- propagates and
refuses the transition.

## The evidence shape

A boundary violation journals one `subagent_packet.boundary_violation` event
per refused attempt, aggregate `packet_id`:

```json
{
  "transition": "settle" | "accept",
  "offending_paths": ["tests/test_config.py"],
  "allowed_files_count": 1
}
```

`offending_paths` is always sorted and always exact -- exactly the paths
outside `allowed_files_json` that the reader found changed, never a
truncated or summarized list. The `PacketRefused` message raised alongside
it names the packet id, the attempted transition, and the same sorted
paths, so the refusal is legible without a database query even before the
event is read back.

This event plus the refusal message is the durable evidence for the
refusal -- no new `control_operations` kind was added for this.

## How a lead recovers

A refused `settle` or `accept` means the packet's worktree currently holds
(or held, at settlement) a change outside its claim. The packet stays in
its prior state (`reserved` or `returned`) and will keep refusing on retry
until the worktree matches its claim. Two ways out:

1. **Restore the out-of-claim file.** If the extra path should never have
   changed, revert it in the worktree (`git checkout -- <path>` or
   equivalent) so the changed-path set is once again a subset of
   `allowed_files`, then retry the same `settle`/`accept` call.
2. **Open a separate packet that owns it.** If the extra change is
   legitimate work that belongs to a different concern, leave it in the
   worktree, create a new packet whose `allowed_files` names that path (and
   whatever else it legitimately touches), and let that packet's own
   `settle`/`accept` account for it. Only after every changed path in the
   worktree is claimed by *some* packet's `allowed_files` will the original
   packet's `settle`/`accept` stop refusing.

A blob-mismatch refusal at `accept` (no out-of-claim path, but the live
snapshot no longer matches what was recorded at `settle`) means the
worktree moved between settlement and acceptance. Re-run `settle` is not
possible (the packet already left `reserved`); the fix is to restore the
allowed file to the content it had at settlement, or -- if the further edit
is legitimate -- reject the packet (`reject`) and re-run the work through a
fresh reservation so settlement measures the actual final state.
