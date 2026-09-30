# INFRA-461 — a shell running a script is opaque to the review gate

Candidate notes for the fix to the Ponytail review gate shipped by
INFRA-398 (PR #369, runtime gen 150).

## Cause

`codex_ponytail_guard` has a **permissiveness fast path**: an input whose
tokens (and raw text, and heredoc bodies) name none of `commit`, `push`,
`reviewer-fix` cannot name a guarded operation, so it is never
classified. That premise is false for a command word that runs text
which is *not in the input*, so INFRA-398 turned the fast path off for
`_OPAQUE_COMMANDS = {".", "source", "eval"}`.

It omitted the shells. A shell in a command position was therefore
treated as transparent, and on a dirty unreviewed tree

```
bash do.sh · sh do.sh · zsh ./scripts/release.sh · bash -c "./do.sh" · bash -s < do.sh
```

all returned `()` from `guarded_invocations` before classification, and
the gate exited 0 — while `prompts/claude-merger.md:64-66` and
`docs/operations/role-runtime-switch.md:494-498` both stated that a
shell given a script file or stdin is gated.

The INFRA-398 fold was otherwise complete: `_shell_runner` already
yields a gated `OPAQUE_COMMAND` for a shell handed a script file, stdin
or an unmodeled option. It was simply never reached. Its one merged test
passed for the wrong reason: the script was named
`script-that-commits.sh`, so the **trigger matched the file name**, not
the shell. Renaming that file to `do.sh` in the merged tree makes the
merged test fail — that is the reproduction.

## The one predicate

```python
def _runs_unread_text(word: str) -> bool:
    return word.rsplit("/", 1)[-1] in _OPAQUE_COMMANDS | _SHELLS
```

* `_SHELLS` is now the module's single list of shells
  (`sh bash zsh dash ksh fish`) and feeds three readers that used to be
  able to disagree: `_REACHES_GIT` (the structural fail-closed
  question), the fast path, and `_classify_segment`'s shell branch.
  `fish` is new here, from the issue's list.
* `_opaque_command_word` is now one line over `_command_words(tokens)`,
  the extracted command-position walker (a punctuation run opens a new
  command position). It replaces the inline `rsplit(...) in
  _OPAQUE_COMMANDS` scan, so there is one spelling of "is this word in a
  command position" and one spelling of "does it run unread text".
  Command position only, unchanged: `grep -rn source src/`, `ls bash`
  and `echo bash do.sh` are still ordinary commands.
* `_analyze_argv` needed no change: it already consults
  `_opaque_command_word(argv)`, so `["bash", "do.sh"]` is gated too.

One behavioural addition inside `_shell_runner`, required by acceptance
bullet 1 (`bash -c "./do.sh"` must be refused): when a `-c` string is
readable and classifies to nothing guarded, the shell is still opaque if
a **command position in that string runs text the gate cannot read**
(`_worktree_script`) — a relative path containing `/`, or an unproven
word (a command substitution, a backquote, `$VAR`). `bash do.sh`,
`bash -c './do.sh'` and `bash -c "$(cat do.sh)"` are the same act, so
they get the same answer, and a transparent prefix (`exec `, `sudo `,
`time `) in front of the script changes nothing —
`_command_words(..., past_prefixes=True)` skips it. A bare program name
(`make`, `pytest`) or an absolute path stays an ordinary program whose
arguments are data — the merged design's core rule, which this does not
touch. Shell basenames are compared lowercased, because the default
macOS filesystem is case-insensitive and `/bin/BASH` really does run
bash.

`fish` is in `_SHELLS` (the command-position question) but is excluded
from the `_REACHES_GIT` alternation (the structural "could this prose
reach git" question): it is the one shell whose name is an ordinary
English word, and including it turned `echo "big fish" & echo "commit
later"` into a hard fail-closed refusal on a **clean** tree that
`record` cannot clear.

No script contents are parsed and no configuration was added.

## Forms (measured through the real `review-gate` CLI entry point)

Exit codes from `<launcher> --repo-root R --state-dir S review-gate`
with `HARNESS_LANE_ROLE=review` and the PreToolUse payload on stdin,
against a real `git init` repository. "before" is the merged tree.

| command | before (dirty) | clean | dirty, unreviewed | after `record` |
|---|---|---|---|---|
| `bash do.sh` | 0 | 0 | **2** | 0 |
| `sh do.sh` | 0 | 0 | **2** | 0 |
| `zsh ./scripts/release.sh` | 0 | 0 | **2** | 0 |
| `/bin/bash do.sh` | 0 | 0 | **2** | 0 |
| `bash -c "./do.sh"` | 0 | 0 | **2** | 0 |
| `bash -s < do.sh` | 0 | 0 | **2** | 0 |
| `sh <<'EOF' ./do.sh EOF` | 0 | 0 | **2** | 0 |
| `bash script-that-commits.sh` (kept) | 2 | 0 | **2** | 0 |
| `bash -c "git commit -am x"` | 2 | 0 | **2** | 0 |
| `bash -c "git status"` | 0 | 0 | 0 | 0 |
| `git status` | 0 | 0 | 0 | 0 |
| `sqlite3 … "select … 'commit'"` | 0 | 0 | 0 | 0 |
| `submit-review --correction "…do not push…"` | 0 | 0 | 0 | 0 |
| `./do.sh` (no shell in the command) | 0 | 0 | 0 | 0 |

Added by the critique fold (same driver, same three repositories):

| command | before | clean | dirty, unreviewed | after `record` |
|---|---|---|---|---|
| `bash -c "$(cat do.sh)"` | 0 | 0 | **2** | 0 |
| ``bash -c "`cat do.sh`"`` | 0 | 0 | **2** | 0 |
| `bash -c "$SCRIPT"` | 0 | 0 | **2** | 0 |
| `bash -c "$HOME/x"` | 0 | 0 | **2** | 0 |
| `bash -c 'exec ./do.sh'` | 0 | 0 | **2** | 0 |
| `bash -c 'sudo ./do.sh'` | 0 | 0 | **2** | 0 |
| `bash -c 'time ./do.sh'` | 0 | 0 | **2** | 0 |
| `/bin/BASH do.sh`, `/BIN/Bash do.sh` | 0 | 0 | **2** | 0 |
| `fish do.sh` | 0 | 0 | **2** | 0 |
| `echo "big fish" & echo "commit later"` | 2 (first fold) | 0 | 0 | 0 |
| `(echo "one fish"; echo "commit later")` | 2 (first fold) | 0 | 0 | 0 |
| `echo "big fish" & wait` | 0 | 0 | 0 | 0 |
| `bash -c "ls src/foo"`, `bash -c "make test"`, `bash -c "do.sh"` | 0 | 0 | 0 | 0 |

"before" in this second table is the first fold (f2744279) except for
the two `fish` prose rows, where it is also the regression the critique
measured against `origin/main`.

Every block names the shell and both repairs, e.g.

```
ponytail-review gate: a command run through `zsh without a -c script the gate
can read` is blocked because the current candidate snapshot has not received
@ponytail-review. Run @ponytail-review …, then run `<launcher> … record` from
that repository and retry. `zsh …` runs text this gate cannot read, so it is
gated on the review exactly like a commit; running the guarded git command
directly is the other way through.
```

`bash -c "git commit -am x"` still blocks as `git commit`, not as an
opaque command: a readable `-c` script is classified, and only what it
proves is reported.

## Critique fold (candidate 57a28668)

Applied: **F1** (Blocker) — `_worktree_script` excluded unproven words,
so `bash -c "$(cat do.sh)"`, the backquote form and `bash -c "$SCRIPT"`
passed: the most literal spelling of "a shell running text the gate
cannot read" defeated this candidate's own acceptance form. The reason
now says "a command substitution" instead of the internal
`@@hermes-substitution@@` mark. **F2** (Blocker) — `_command_words`
returns only the first word of a simple command, so `exec `, `sudo ` or
`time ` in front of `./do.sh` hid it; `_worktree_script` now walks past
`_COMMAND_PREFIXES` (`exec`, `command`, `nohup`, `_EXEC_WRAPPERS`) and
their options. The fast path deliberately does **not** do this — see F3.
**F5** (Minor, measured regression) — `fish` removed from the
`_REACHES_GIT` alternation. **F4** (Minor) — shell basenames compared
lowercased at the three reads (`_runs_unread_text`, `_analyze_argv`,
`_classify_segment`).

### Follow-on issues (not fixed here, with the reason)

* **F3 (Major) — a wrapper that runs the shell.** `env bash do.sh`,
  `command/nice/nohup/time/setsid/sudo bash do.sh`, `timeout 10 bash
  do.sh`, `echo do.sh | xargs bash`, `busybox sh do.sh`, `exec bash
  do.sh` and `bash -c 'exec bash do.sh'` all still exit 0 on a dirty
  unreviewed tree. This is INFRA-461's own defect one level up: the fast
  path asks `_opaque_command_word`, which reads the command position, so
  a wrapper hides the shell (`nice bash script-that-commits.sh` blocks
  only because the trigger matches the file NAME — the same wrong-reason
  pass this issue exists to close). The cheap fix — letting the fast
  path see past a transparent prefix — was measured by the critique in a
  scratch copy: it closes 7 of 11 on a dirty tree but turns `nice bash
  do.sh`, `time bash do.sh`, `setsid bash do.sh` and `xargs bash` into
  exit 2 on a **clean** tree, an unclearable `_EXEC_WRAPPERS` refusal
  that `record` does not lift, so `timeout 600 bash ci.sh` becomes
  permanently unrunnable in a review lane. It also leaves `timeout 10
  bash do.sh` and `busybox sh do.sh` open (the numeric argument and the
  applet take the command slot). A correct fix routes *wrapper + shell*
  into `_shell_runner` so it is gated on the review and clearable by
  `record` — a change to how `_EXEC_WRAPPERS` is handled, a different
  blast radius from this issue. Trading a rare accident for a routine
  outage is exactly the "too defensive" class the operator rule names.
* **N3 (pre-existing) — unclearable structural refusals.**
  `cat do.sh | bash`, `bash <(cat do.sh)`, `sh -c './do.sh' &` and
  `fish do.sh &` exit 2 on a clean, a dirty AND a recorded tree: they
  are structural fail-closed shapes (`<(`, `&`, "a pipeline cannot carry
  git commit or push"), not review decisions, so `record` does not clear
  them and no command does. Identical on `origin/main`, so not a
  regression, but it violates the simple-and-agent-repairable rule and
  wants its own issue.

## Boundary, deliberately left alone

* **`./do.sh` typed on its own is unchanged (exit 0) — operator
  decision (critique N1, recommendation: keep).** Acceptance
  bullet 4 forbids changing non-shell commands' behaviour, and the
  merged design's rule is that an ordinary program's execution is safe.
  Only a shell is asked whether it was handed unread text. If the
  operator wants every worktree-local script execution gated, that is a
  separate decision (one predicate, `_classify_segment`, wider blast
  radius: `./gradlew`, `scripts/setup.sh`, …) — recorded here, not taken.
* **`bash -c "do.sh"`** (a bare name, no `./`) stays allowed: a bare
  name is not executed from the cwd unless `.` is in PATH (critique N2).
  `bash -c "$DIR/x"`, which the first fold left open, is now gated by
  F1.
* Script contents are not parsed, and nothing was made configurable.

## Review contract (`docs/review-contract.md`) for this operation

* **Entry point.** The `review-gate` CLI command —
  `codex_ponytail_guard.main(["hook", "--review-lane-only"])` →
  `handle_hook_payload`. A PreToolUse hook **decision**: exit 0 allows,
  exit 2 blocks with the reason on stderr.
* **State change and side effects.** None. The gate writes nothing — no
  row, no event, no file, not even on a block. The only writer in the
  module is the separate `record` command, which overwrites one marker
  inside the repository's git dir.
  `test_a_block_writes_nothing_and_replays_identically` pins it for the
  new forms' code path as well (same decision function).
* **Identity check.** The canonical snapshot hash of the command's
  effective repository (worktree tree + index tree) against the hash in
  that repository's marker — never a timestamp, never "the last
  review". An `OPAQUE_COMMAND` invocation resolves and snapshots exactly
  like a guarded git invocation, which is why the new forms answer
  `clean → 0`, `dirty+unreviewed → 2`, `recorded → 0`.
  `test_a_changed_snapshot_reblocks` pins the hash comparison.
* **Retry and recovery.** Replay of the identical payload is idempotent
  by construction (a pure read returning the same decision), and the
  block prints its own clearing command (`record`) plus the second way
  through (run the guarded git command directly) — the
  simple-and-agent-repairable rule.
* **Refusal behavior.** Exit 2 with a typed reason naming the opaque
  command word; zero writes.

Skipped contract cases, and why: *duplicate/replay* is covered as
idempotence of a pure read — there is no durable effect to deduplicate;
*interrupted external action* and *competing mutation* cannot occur —
the gate performs no external action and takes no lock, and a concurrent
worktree change simply produces a different snapshot hash on the next
call, which is the normal path already covered; *follow-on lifecycle
transition* does not exist for a hook decision. The marker's own
lifecycle (record → invalidate → re-record) is exercised in
`tests/test_codex_ponytail_guard.py`.

## Tests

* `tests/test_review_gate.py` (real CLI entry point, real git repos):
  `test_a_shell_running_a_script_is_opaque_whatever_the_script_is_called`
  — every form above on a clean tree (0), dirty unreviewed (2, naming
  the shell, `@ponytail-review`, the `record` command and the direct-git
  way through) and after `record` (0). `script-that-commits.sh` is kept
  as the last form. Negative controls joined `UNGUARDED` (asserted 0 on
  both a clean and a dirty unreviewed tree): `bash -c "git status"`,
  `git status`, the `sqlite3` select quoting `commit`, `./do.sh`;
  `bash -c "git commit -am x"` joined the literal-commit block test.
* `tests/test_codex_ponytail_guard.py`:
  `test_a_shell_running_a_script_is_classified_without_a_guarded_word`
  asserts on `guarded_invocations` that each form (including `bash -x
  do.sh`, `bash < do.sh`, `fish do.sh` and the argv list form) yields
  exactly one `OPAQUE_COMMAND` with `unresolvable is None` and a `via`
  naming the shell — while asserting the text contains no guarded word
  at all, which is the fast-path property;
  `test_readable_shell_scripts_and_non_shell_commands_are_unchanged`
  pins the negatives. The six neutral-name forms were also added to
  `test_a_command_the_gate_cannot_read_is_gated_on_the_review`.
* Prompt and runbook: unchanged. Both already claimed exactly this
  behaviour — the claim was true of the design and false of the code,
  and the code now matches. `test_the_prompt_and_runbook_claim_exactly
  _the_gated_commands` stays green.

The critique fold adds, in `tests/test_review_gate.py`, the F1/F2/F4
forms and `fish do.sh` to `SHELL_SCRIPT_FORMS` (so each is measured
clean → 0, dirty → 2, recorded → 0) plus an assertion that no reason
ever contains the internal `@@` mark; the three `fish`-in-prose cases to
`UNGUARDED`; and
`test_the_word_fish_in_prose_never_fails_closed`, which also pins that a
`fish` in command position is still opaque. `tests/test_codex_ponytail
_guard.py` gains the same forms on `guarded_invocations` with their
expected `via`, and the prose and readable-`-c` negatives.

Run: `PYTHONPATH=src python -m pytest tests/test_codex_ponytail_guard.py
tests/test_review_gate.py tests/test_ponytail_seat_hook.py -q` → **64
passed** (63 before the fold). With
`tests/test_merger_prompt.py tests/test_operating_model_prompts.py`
added: 85 passed, 1 failed —
`test_merger_prompt.py::test_prompt_is_one_operational_paragraph`, which
fails identically on `origin/main` (the prompt has five paragraphs, not
three) and is untouched by this change.
