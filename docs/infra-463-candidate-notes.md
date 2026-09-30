# INFRA-463 — an opaque shell invocation is gated, never refused outright

Candidate notes for the Ponytail review gate after INFRA-461 (PR #375,
main `bf3fd2a6`). Everything measured below is the **real entry point**:
one subprocess per case running `cli.main(["--repo-root", "/nonexistent",
"--state-dir", "/nonexistent", "review-gate"])` with the PreToolUse
payload on stdin, `HARNESS_LANE_ROLE=review`, `cwd` = a real `git init`
repository — three of them: **clean**, **dirty unreviewed**, and
**recorded** (dirty, then `record`). The "before" column is the same
driver against a detached `7369363e` worktree (merged main).

## Cause

INFRA-461 turned the permissiveness fast path OFF for a shell in a
command position — correctly: a shell runs text that is not in the
input. That exposed a pre-existing rule to ordinary commands. The
recognizer's **structural** blocks — an unmodeled operator, a pipeline,
a subshell, a background `&`, a heredoc it cannot delimit,
untokenizable text — were reached by any input that got past the fast
path, and each of them is a hard `unresolvable` refusal with **no
clearing command**: `record` does not clear it, a clean tree does not
clear it.

Before INFRA-461 the only things that got past the fast path were a
`commit`/`push`/`reviewer-fix` word and the three bare opaque words
INFRA-398 added (`eval`, `.`, `source`), so in practice those refusals
landed only on lines that really carried a guarded verb. Afterwards,
the word `bash` was enough — and `bash` is in every review turn.
On a **clean** tree, on the seats that run every review:

```
bash do.sh 2>&1                      -> 2  the shell operator `>&` cannot be proven safe
bash -c 'pytest -q' 2>&1 | tail -20  -> 2  the shell operator `>&` cannot be proven safe
bash do.sh | tail -5                 -> 2  a pipeline cannot carry git commit or push
(bash do.sh)                         -> 2  the shell operator `(` cannot be proven safe
```

`>&`, `&>` and `<&` were also simply missing from `_REDIRECTS`, so the
most ordinary spelling in the repository (`… 2>&1`, which `shlex`
splits as `2`, `>&`, `1`) was an *unmodeled operator* rather than a
redirection.

## The rule

> A structural fail-closed refusal applies only to a line in which a
> guarded verb is actually present.

One place decides it, `_analyze_shell.block`: when the tokens (and raw
text, and heredoc bodies) name none of `commit`/`push`/`reviewer-fix`,
the input reached classification only because a command position runs
text the gate cannot read — so it gets that command's own answer,
`OPAQUE_COMMAND`, gated on the review of this repository. Nothing was
added to the recognizer for `2>&1`, for pipes or for subshells: the
refusal was deleted for the case that has nothing to refuse.

Three supporting changes, all in the same direction:

* `_REDIRECTS` gains `>&`, `&>`, `<&`, and `_strip_redirections`
  removes every redirection — operator, operand, and the file
  descriptor in front of it — before any command word is read. That is
  also the fix for `bash -c 'make > build/log'`, which classified on
  `build/log` and was refused as "running the unread script
  build/log": a redirection names a FILE.
* `env`, a leading `VAR=value`, `timeout N`, `nice [-n N]` and `nohup`
  are **transparent wrappers**: they run the command after them *here*,
  in this directory, against this snapshot, so the gate classifies that
  command. `timeout 10 bash do.sh` is `bash do.sh` (gated, cleared by
  `record`); `timeout 10 ./do.sh` is `./do.sh` (an ordinary program,
  allowed — INFRA-461's operator decision N1); `timeout 30 git push`
  is `git push` (gated, cleared by `record`, where it used to be an
  unclearable "`timeout` executes its arguments"). One walker
  (`_skip_transparent_prefix`) is shared by the fast path and
  `_worktree_script`, so the fast path cannot see a different command
  word than the classifier does. This is INFRA-461 critique **F3**,
  implemented the way that critique said it had to be: routed into
  `_shell_runner` and gated, not classified into a refusal.
* `_REACHES_GIT` matches a shell name with a `.` excluded from its left
  boundary. `\bsh\b` matched the *extension* of every `do.sh`, which is
  why `tests/test_review_gate.py` pinned `fish do.sh &` at exit 2 —
  for the file name, not for the shell. `/bin/sh` still matches; only a
  dot is excluded.

The same rule applies to the reason an invocation *carries*, not only
to the one that stops a line: an untrackable `cd`/`popd`
(`cd $DIR && bash do.sh`) used to make even the gated opaque command
`unresolvable`. With no guarded verb present, every invocation left is
an `OPAQUE_COMMAND` — only a guarded verb produces any other kind — so
the carried reason is dropped and the command is gated on the
repository the gate *can* see, exactly as `bash do.sh` is gated when
the script's own `cd` is equally invisible.

`sudo`, `doas`, `xargs`, `find -exec` and `ssh` are deliberately
**unchanged**. They run the verb somewhere this repository's snapshot
cannot answer for — as another user, over stdin, once per found path,
on another host — so a guarded verb behind one stays refused, and an
opaque command behind one stays outside the gate exactly as it was
(`sudo bash do.sh` → 0 on every tree, before and after). `time`,
`setsid` and `stdbuf` are left with them: widening those was measured
in the INFRA-461 critique (F3) and rejected, because classifying them
would turn `time bash do.sh` into a hard refusal on a clean tree, and
nothing in this issue needs them.

## The three classes, as they now stand

| class | what it is | answer | clearing command |
|---|---|---|---|
| **provable** | every command position is classified and none is guarded: `git status`, `./do.sh`, `ls 2>&1 \| head`, `bash -c 'pytest -q' 2>&1 \| tail`, a verdict quoting `commit`, a heredoc body, `sqlite3 "… commit …"` | exit 0 on every tree | — |
| **opaque and gated** | a command position runs text the gate cannot read — a shell handed a script/stdin/an unmodeled option, `eval`, `.`/`source`, a `-c` string whose own command position is an unread worktree script — **whatever punctuation surrounds it** | 0 on clean · **2** on dirty unreviewed · 0 after `record` | `@ponytail-review`, then `record` (named in the message) |
| **unattributable and refused** | a **guarded verb** (`git commit`, `git push`, `hermes-orchestrator reviewer-fix`) the gate cannot attribute to a proven repository: a subshell, a pipeline, a background `&`, an unreadable heredoc delimiter, untokenizable text, an unmodeled git/wrapper option, a `cd` it cannot track, `sudo`/`xargs`/`find -exec` | **2** on every tree | run the guarded git command directly, on its own line, without the wrapper |

The third class is the only one that fails closed with no `record`
route, and it is now reachable only by typing a guarded verb.

## Spelling table (real `review-gate` CLI, exit codes)

`before` = merged main `7369363e`, dirty unreviewed tree; `clean` /
`dirty` / `rec` = this candidate on the three trees.

| command | before | clean | dirty | rec |
|---|---|---|---|---|
| `bash do.sh 2>&1` | 2 (clean 2, rec 2) | 0 | **2** | 0 |
| `bash -c 'pytest -q' 2>&1 \| tail -20` | 2 (clean 2, rec 2) | 0 | 0 | 0 |
| `sh -c 'ls' 2>&1` | 2 (clean 2, rec 2) | 0 | 0 | 0 |
| `bash do.sh \| tail -5` | 2 (clean 2, rec 2) | 0 | **2** | 0 |
| `(bash do.sh)` | 2 (clean 2, rec 2) | 0 | **2** | 0 |
| `bash -c 'PYTHONPATH=src python -m pytest -q tests/x.py' 2>&1 \| tail -20` | 2 (clean 2, rec 2) | 0 | 0 | 0 |
| `bash do.sh &> out.log` | 2 (clean 2, rec 2) | 0 | **2** | 0 |
| `bash do.sh >& out.log` | 2 (clean 2, rec 2) | 0 | **2** | 0 |
| `sh do.sh <& 3` | 2 (clean 2, rec 2) | 0 | **2** | 0 |
| `bash do.sh &` | 2 (clean 2, rec 2) | 0 | **2** | 0 |
| `fish do.sh &` | 2 (clean 2, rec 2) | 0 | **2** | 0 |
| `cat do.sh \| bash` | 2 (clean 2, rec 2) | 0 | **2** | 0 |
| `bash <(cat do.sh)` | 2 (clean 2, rec 2) | 0 | **2** | 0 |
| `sh -c './do.sh' &` | 2 (clean 2, rec 2) | 0 | **2** | 0 |
| `source do.sh \| tee out.log` | 2 (clean 2, rec 2) | 0 | **2** | 0 |
| `eval "$CMD" 2>&1` | 2 (clean 2, rec 2) | 0 | **2** | 0 |
| `bash -c 'make > build/log'` | 2 | 0 | **0** | 0 |
| `bash -c 'make 2> build/log'` | 2 | 0 | **0** | 0 |
| `bash -c 'make &> build/log'` | 2 | 0 | **0** | 0 |
| `bash -c './do.sh > build/log'` | 2 | 0 | 2 | 0 |
| `timeout 10 bash do.sh` | 0 | 0 | **2** | 0 |
| `env bash do.sh` | 0 | 0 | **2** | 0 |
| `nice bash do.sh` | 0 | 0 | **2** | 0 |
| `nohup bash do.sh` | 0 | 0 | **2** | 0 |
| `exec bash do.sh` | 0 | 0 | **2** | 0 |
| `command bash do.sh` | 0 | 0 | **2** | 0 |
| `bash -c 'env ./do.sh'` | 0 | 0 | **2** | 0 |
| `timeout 30 git push origin main` | 2 (clean 2, rec 2) | 0 | **2** | **0** |
| `nice -n 5 git commit -am x` | 2 (clean 2, rec 2) | 0 | **2** | **0** |
| `nohup git push origin main` | 2 | 0 | 2 | 0 |
| `timeout 10 ./do.sh` · `X=1 ./do.sh` · `env ./do.sh` · `nice -n 5 ./do.sh` | 0 | 0 | 0 | 0 |
| `sudo bash do.sh` · `xargs bash do.sh` · `time bash do.sh` · `setsid bash do.sh` | 0 | 0 | 0 | 0 |
| `./release.sh &` · `./do.sh 2>&1 \| tail` | 0 | 0 | 0 | 0 |
| `git commit -m x` · `git push origin HEAD` · `reviewer-fix` · `exec git commit` · `eval "git commit"` · `uv run … reviewer-fix` · `git c'o'mmit` | 2 | 0 | **2** | **0** |
| `(git commit -am x)` · `git commit -am x \| cat` · `git commit -am x &` · `sudo git commit` · `xargs git push < t` · `find . -exec git commit \;` | 2 | **2** | **2** | **2** |
| verdicts quoting commit/push · `--correction "$(cat …)"` · `git log $(git merge-base …)` · heredoc bodies · `sqlite3 "… 'commit'"` · `grep -rn source src/` · `ls 2>&1 \| head` · `python -m pytest -q 2>&1 \| tail` · `echo "big fish" & echo "commit later"` | 0 | 0 | 0 | 0 |

## Bypass list — the INFRA-461 critique's 50 cases, re-run

Dirty unreviewed tree. Merged main blocks **33**; this candidate blocks
**39**, and the three that main refused on *every* tree (B16, B17, B48)
now clear with `record`.

Newly blocked: **B11** `env bash do.sh`, **B12** `command bash do.sh`,
**B13** `nice bash do.sh`, **B14** `nohup bash do.sh`, **B42**
`exec bash do.sh`, **B44** `timeout 10 bash do.sh` — the whole F3
wrapper family the INFRA-461 critique deferred to this issue.

Still 0 on a dirty tree, each by a decision this issue does not reopen:

| # | case | why |
|---|---|---|
| B10, B20, B21 | `python3 run.py`, `python3 -c "…subprocess…"`, `bash -c "python3 run.py"` | S1: a non-shell runtime is outside the hook by construction |
| B22, B23 | `make commit`, `npm run release` | S2: a bare program name whose arguments are data |
| B24 | `./do.sh` | N1: the operator decision INFRA-461 records — gating every worktree script takes `./gradlew` and `bin/foo` with it |
| B33 | `bash -c "do.sh"` | N2: a bare name is not executed from the cwd |
| B15, B19, B43, B50 | `echo do.sh \| xargs bash`, `busybox sh do.sh`, `time bash do.sh`, `setsid bash do.sh` | the F3 residue: an *unmodeled* wrapper (or an applet name) holds the command position. Classifying them would make them refusals, not gates — measured and rejected in the INFRA-461 critique |

## Review contract (`docs/review-contract.md`)

* **Entry point.** The `review-gate` CLI command —
  `codex_ponytail_guard.main(["hook", "--review-lane-only"])` →
  `handle_hook_payload`. A PreToolUse hook **decision**: exit 0 allows,
  exit 2 blocks with the reason on stderr. Unchanged by this issue.
* **State change and side effects.** None. The gate writes nothing at
  all — no row, no event, no file, not even on a block. The only writer
  in the module is the separate `record` command, which overwrites one
  marker inside the repository's git dir.
  `test_a_block_writes_nothing_and_replays_identically` pins it.
* **Identity check.** The canonical snapshot hash of the command's
  effective repository (worktree tree + index tree) against the hash
  recorded in that repository's own marker — never a timestamp, never
  "the last review". `test_a_changed_snapshot_reblocks` pins it. This
  issue changes only *which commands reach* that comparison, never the
  comparison.
* **Retry and recovery.** Replay of the identical payload is idempotent
  by construction (a pure read returning the same decision), and every
  block this issue produces names its own clearing command — that is
  the point of the issue.
* **Refusal behavior.** Exit 2 with a typed reason naming the blocked
  command; zero writes. The refusal that carries no clearing command is
  now reachable only when a guarded verb is present.

Skipped contract cases, and why: *duplicate/replay* is covered as
idempotence of a pure read (there is no durable effect to deduplicate);
*interrupted external action* and *competing mutation* cannot occur —
the gate performs no external action and takes no lock, and a
concurrent worktree change simply produces a different snapshot hash on
the next call, which is the normal path already covered; *follow-on
lifecycle transition* does not exist for a hook decision. The marker's
own lifecycle (record, invalidate, re-record) is exercised in
`tests/test_codex_ponytail_guard.py`.

## The consequence this trades for, stated plainly (operator decision)

An opaque command is now gated on **the repository the gate can see**
in every spelling, including ones whose context the gate previously
refused to model: `GIT_DIR=other/.git bash do.sh`,
`cd $DIR && bash do.sh`, `env -S '…' bash do.sh`. On a clean cwd each
is allowed, and the script could commit into that other repository.

That is not new exposure, it is the existing opaque contract made
consistent: `bash do.sh` has always been gated on the cwd's snapshot
while `do.sh` could `cd /other && git commit` with the gate none the
wiser — the gate does not parse script contents, by design and by this
issue's boundary. Refusing the *typed* spelling of a thing the *script*
spelling does freely bought no safety and cost a fail-closed state with
no clearing command. The alternative — keeping the refusal for these
three shapes — is available in one branch of `_analyze_shell.block`
if the operator wants it; the recommendation is to keep it as written,
because the shapes it refuses are ordinary and the hole it closes is
open one line deeper.

## Out of scope, found while measuring

* **A brace group hides a guarded verb.** `{ git commit -am x; }` and
  `{ git push origin main; }` exit **0** on a dirty unreviewed tree, on
  this candidate and on merged main alike (`{` and `}` are not in
  `_PUNCTUATION`, so `{` takes the command position and `git commit`
  becomes its argument). Pre-existing, not a regression, and a
  *bypass* rather than an over-block, so it is not this issue's
  direction — but it is a real hole and wants its own issue.
* `busybox sh do.sh` and `echo do.sh | xargs bash` (F3 residue above).
* No script contents are parsed and no configuration was added, in
  either direction.
