# INFRA-473 diagnosis — wrappers that run a shell

Measured on merged main `f0b77c86` through the **real entry point**:
`cli.main(["--repo-root", "/nonexistent", "--state-dir", "/nonexistent",
"review-gate"])` with a PreToolUse payload on stdin,
`HARNESS_LANE_ROLE=review`, `cwd` = a real `git init` repository in
three states: **clean**, **dirty unreviewed**, **recorded** (dirty, then
`codex_ponytail_guard.main(["record"])`). Columns are exit codes
clean / dirty / recorded.

## Premise check: `bash -c` / `sh -c` / heredoc-to-shell are NOT bypasses

The dispatch brief framed this issue as "gate a mutating command run
through `bash -c`, `sh -c`, `env … bash -c`, `timeout N bash -c`,
`nohup sh -c`, or a heredoc fed to a shell". That half of the premise is
wrong on main: `_shell_runner` already recurses into a `-c` script with
the same classifier (`_analyze_shell`), and INFRA-461/463 already gate a
shell fed a script file, stdin or a heredoc. Every shape passes through
the gate today:

| command | c / d / r |
|---|---|
| `bash -c 'git commit -am x'` · `sh -c 'git push origin main'` · `zsh -c …` | 0 / **2** / 0 |
| `env FOO=1 bash -c 'git commit -am x'` · `timeout 10 bash -c …` · `nohup sh -c …` | 0 / **2** / 0 |
| `bash -c "bash -c 'git commit -am x'"` (nested) | 0 / **2** / 0 |
| `bash -c 'sh -c "timeout 5 git push origin main"'` (nested + wrapper) | 0 / **2** / 0 |
| `bash -c './do.sh'` | 0 / **2** / 0 |
| `bash <<'X'` / `git commit -am x` / `X` (heredoc to a shell) | 0 / **2** / 0 |
| `sh <<X` / `./do.sh` / `X` · `bash -s < do.sh` | 0 / **2** / 0 |
| `echo "bash -c 'git commit -am x'"` · `echo bash do.sh` · `cat <<'X'` quoting it | 0 / 0 / 0 |

The recursion's depth is bounded by the input: each level classifies a
strictly shorter substring (a `-c` operand is one token of its parent),
so no separate depth counter is needed and none is added.

The authoritative Linear scope (`linear issue view INFRA-473`) is the
other half: the **unmodeled** wrappers of INFRA-461 critique F3 /
INFRA-463 residue. That is what this issue implements.

## The actual bypasses

| command | c / d / r | why |
|---|---|---|
| `echo do.sh \| xargs bash` · `xargs bash` · `xargs -n1 bash do.sh` · `xargs -I {} bash -c 'echo {}'` | 0 / **0** / 0 | `xargs` holds the command position; the fast path never sees `bash` |
| `busybox sh do.sh` · `busybox ash do.sh` | 0 / **0** / 0 | `busybox` holds it; `ash` is not in `_SHELLS` |
| `time bash do.sh` · `time -p bash do.sh` · `/usr/bin/time -o t.log bash do.sh` | 0 / **0** / 0 | `time` holds it |
| `setsid bash do.sh` · `setsid -w bash do.sh` | 0 / **0** / 0 | `setsid` holds it |
| `stdbuf -o0 bash do.sh` · `stdbuf -o 0 bash do.sh` | 0 / **0** / 0 | `stdbuf` holds it |
| **`busybox sh -c 'git commit -am x'`** | 0 / **0** / 0 | a guarded verb passes: `busybox` is classified as an ordinary program, so its arguments are data |

And the over-refusals on the other side — a guarded verb behind a
wrapper that runs it *here* is refused with no clearing command:

| command | c / d / r |
|---|---|
| `time git push origin main` · `setsid git commit -am x` · `time git commit -am x` | **2 / 2 / 2** ("`time` executes its arguments and is not modeled") |
| `xargs bash -c 'git commit -am x'` | 2 / 2 / 2 |

Unchanged and correct: `time make test`, `stdbuf -o0 pytest -q`,
`time ./do.sh`, `setsid ./do.sh` → 0/0/0; `sudo git commit`,
`xargs git commit`, `find . -exec git commit \;` → 2/2/2;
`sudo bash do.sh` → 0/0/0 (out of scope: another user).

## Where the parsing lives

All in `src/hermes_orchestrator/codex_ponytail_guard.py`:

* `_TRANSPARENT_WRAPPERS` / `_WRAPPER_VALUE_OPTIONS` / `_skip_wrapper` /
  `_skip_transparent_prefix` — the one walker for "a wrapper that runs
  the command after it here". Shared by the fast path
  (`_command_words` → `_unread_command_word`), by `_classify_segment`'s
  generic transparent branch, and imported by
  `claude._command_position` (INFRA-394 correction).
* `_EXEC_WRAPPERS` — where `time`, `setsid`, `stdbuf`, `xargs` sit
  today: the fast path cannot see past them, and `_classify_segment`
  refuses them outright when a guarded verb makes it look.
* `_SHELLS` — the one shell list; `_REACHES_GIT` reads it minus `fish`
  (prose-matching exclusion).
* `_shell_runner` — the `-c` recursion and the opaque answer.

Siblings: INFRA-464 (`env -C`/`env -S`) and INFRA-468 (brace groups) are
**not merged** on `f0b77c86` (`git log origin/main --grep INFRA-46[48]`
is empty), so there is no parsing of theirs to reuse; this change
touches neither `env` option handling nor `{`/`}`.

## The fix (smallest)

1. `time`, `setsid`, `stdbuf` run the command after them here, in this
   directory, against this snapshot (`time` measures it, `setsid` gives
   it a new session, `stdbuf` sets buffering through the environment).
   Move them from `_EXEC_WRAPPERS` into `_TRANSPARENT_WRAPPERS` with
   their value-taking options (`time -o/-f`, `stdbuf -i/-o/-e`).
   Consequence: `time bash do.sh` is gated and cleared by `record`, and
   `time git push` becomes gated instead of an unclearable refusal. The
   INFRA-461 critique's objection ("would turn `time bash build.sh`
   into a clean-tree refusal") no longer holds after INFRA-463: an
   opaque command behind a transparent wrapper is gated, not refused.
2. `busybox APPLET …` runs the applet here: `busybox` joins
   `_TRANSPARENT_WRAPPERS` (no options). `ash` (busybox's shell) joins
   `_SHELLS` and, like `fish`, is kept out of the prose regex
   `_REACHES_GIT` because it is an ordinary English word.
3. `xargs` stays in `_EXEC_WRAPPERS` (its arguments come from stdin):
   the fast-path walker steps over `xargs` and its options so the shell
   behind it is seen, and `_classify_segment` classifies `xargs SHELL …`
   as that shell (gated) while `xargs git commit` keeps its refusal.

Because `_TRANSPARENT_WRAPPERS` is imported by `claude._command_position`,
`time hermes-orchestrator candidate-ready` becomes began-execution
evidence there too — the same property, one list.
