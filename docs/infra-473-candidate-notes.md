# INFRA-473 — wrappers that run a shell are gated, not bypassed

Diagnosis: `docs/infra-473-diagnosis.md` (base `f0b77c86`). Every table
below is the real `review-gate` CLI entry point on three real
repositories: clean / dirty unreviewed / recorded.

## Premise correction

`bash -c '…'`, `sh -c`, `zsh -c`, `env … bash -c`, `timeout N bash -c`,
`nohup sh -c`, nested `bash -c "sh -c '…'"` and a heredoc fed to a shell
were **already gated** on main (0 / 2 / 0): `_shell_runner` recurses into
a `-c` script with the same `_analyze_shell`, and INFRA-461/463 gate a
shell given a file, stdin or a heredoc. The Linear scope is the
unmodeled-wrapper residue (INFRA-461 critique F3), which is what changed.

## What changed (one classifier, extended)

`src/hermes_orchestrator/codex_ponytail_guard.py`:

1. `time`, `setsid`, `stdbuf`, `busybox` moved into
   `_TRANSPARENT_WRAPPERS` (out of `_EXEC_WRAPPERS`), with their
   value-taking options in `_WRAPPER_VALUE_OPTIONS` (`time -o/-f`,
   `stdbuf -i/-o/-e`). They run the command after them here, so the
   existing walker (`_skip_wrapper` / `_skip_transparent_prefix`) and the
   existing classifier branch decide on that command. No new branch.
2. `ash` (busybox's shell) joins `_SHELLS`; `_PROSE_WORD_SHELLS`
   (`fish`, `ash`) names the shells kept out of the prose regex
   `_REACHES_GIT`, replacing the inline `- {"fish"}`.
3. `xargs` stays in `_EXEC_WRAPPERS`. `_skip_xargs` steps over its
   options (GNU and BSD: `-J`, `-R`, `-S` take a value) and collects
   its replacement strings (`-I`, `-J`, `-i`, `--replace`). Both walkers
   treat the word after them as a command position, in the SAME loop
   that consumes transparent wrappers (no recursion, see the
   disposition of B2). Because xargs APPENDS stdin to that command, the
   gate reads only a prefix of it, so behind xargs it refuses ("`xargs`
   executes its arguments … run the git command directly") when:
   * a wrapper has nothing after it (`xargs env`, `xargs time`,
     `xargs timeout 10`, `xargs busybox`): stdin names the command;
   * the program is the replacement string, `{}` or `%`;
   * the program is `git` (or the launcher) with no literal subcommand
     (`xargs git`, `xargs git -C .`, `xargs env git`);
   * a shell's `-c` script contains the replacement string
     (`xargs -I{} sh -c '{}'`, `xargs -I{} bash -c 'echo {}'`);
   * the command is a guarded verb, anywhere behind it (as before).
   Otherwise the command is classified as usual: an opaque shell →
   gated; an ordinary program or read-only git with a literal
   subcommand (`xargs grep -n commit`, `xargs git show`, `xargs git
   add`) → allowed. Bare `xargs` runs `echo` and is allowed.
3a. `caffeinate`, `ionice`, `chrt`, `taskset`, `script FILE` and
   `watch` join `_TRANSPARENT_WRAPPERS` (value options per wrapper;
   `chrt`/`taskset`/`script` take one operand before the command).
   `watch` without `-x` and `script -c STRING` hand their command to
   `sh -c`, so `_wrapped_shell_text` reads it as shell text (`watch
   'bash do.sh'` is a shell). `caffeinate`, `ionice`, `watch`, `script`
   left `_EXEC_WRAPPERS`: a verb behind them is gated, not refused.
3b. `find` is NOT read clause by clause (reverted in the second fold,
   operator decision after the recritique of 454e9cde). It stays in
   `_EXEC_WRAPPERS` exactly as on main: a line that reaches a guarded
   verb through `find` is refused 2/2/2. The one addition kept is in the
   command-position walker (`_command_words`): the word after `-exec`,
   `-execdir`, `-ok`, `-okdir` is a command position, so `find . -exec
   bash {} \;` is gated (0/2/0; main 0/0/0).
3d. Options are read the way `getopt` reads them (`_short_cluster`,
   second fold): `-dn 1` is `-d -n 1`, `-qc 'git commit'` is `-q -c
   'git commit'`. `_skip_wrapper`, `_skip_xargs` and
   `_wrapped_shell_text` all use it; xargs's optional-value options
   `-e`, `-i`, `-l` take only the rest of their cluster.
3c. The hook fails CLOSED: any unexpected exception from classification
   exits 2 with "the gate could not classify this command (<name>), so
   it fails closed; run the guarded command directly, on its own line".
4. Depth bound: `_analyze_shell` counts nesting (`_MAX_NESTING = 32`,
   a `ContextVar`). Before, `echo $(echo $(… git commit …))` ~1000 deep
   (an 8 KB command) raised `RecursionError` out of the hook — an exit
   that is neither allow nor block. Past the bound the outermost level
   answers by INFRA-463's rule: a guarded verb fails closed with "run
   the guarded command directly, on its own line"; otherwise the
   command is gated and cleared by `record`.

`claude._command_position` imports `_TRANSPARENT_WRAPPERS`, so
`time hermes-orchestrator candidate-ready` is now began-execution
evidence there too (docstring updated; one list, no drift).

## Results (clean / dirty / recorded)

| command | before | after |
|---|---|---|
| `echo do.sh \| xargs bash` · `xargs -n1 bash do.sh` · `busybox sh do.sh` · `busybox ash do.sh` · `time [-p] bash do.sh` · `/usr/bin/time -o t.log bash do.sh` · `setsid [-w] bash do.sh` · `stdbuf -o0 bash do.sh` · `time setsid stdbuf -o0 bash do.sh` | 0/0/0 | 0/**2**/0 |
| `busybox sh -c 'git commit -am x'` | 0/**0**/0 (bypass) | 0/2/0 |
| `time git push` · `setsid git commit` · `stdbuf -o0 git commit` · `time bash -c "setsid sh -c 'stdbuf -o0 git push …'"` | 2/2/2 (no clearing command) | 0/2/0 |
| `git ls-files \| xargs grep -n commit` | 2/2/2 | 0/0/0 |
| `time make test` · `stdbuf -o0 pytest -q` · `time ./do.sh` · `setsid ./do.sh` · `busybox ls` · `xargs -I {} bash -c 'echo {}'` · `echo time bash do.sh` · `echo "an ash tree" & echo "commit later"` | 0/0/0 | 0/0/0 |
| `sudo git commit` · `xargs git commit` · `xargs bash -c 'git commit -am x'` · `find . -exec git commit \;` | 2/2/2 | 2/2/2 |
| `echo commit -am x \| xargs git` · `xargs env git` · `echo git commit -am x \| xargs env` (time, nice, command, nohup, setsid, stdbuf, busybox, timeout) · `xargs -I{} sh -c '{}'` · `xargs -J % git commit` · `xargs -R 1 git commit` · `echo reviewer-fix \| xargs hermes-orchestrator` | 2/2/2 (01606115: **0/0/0**) | 2/2/2 |
| `caffeinate -i bash do.sh` · `script -q /dev/null bash do.sh` · `watch 'bash do.sh'` · `ionice -c3 bash do.sh` · `taskset -c 0 bash do.sh` · `find . -exec bash {} \;` · `xargs -J % bash %` · `xargs -I{} bash -c 'echo {}'` | 0/0/0 | 0/2/0 |
| `chrt -f 1 git commit` · `taskset 1 git commit` | 0/**0**/0 (bypass) | 0/2/0 |
| `caffeinate git commit` · `watch 'git commit -am x'` · `script -q f git commit` | 2/2/2 | 0/2/0 |
| `find . -name '*.py' -exec grep -n commit {} +` | 2/2/2 | 2/2/2 (accepted over-refusal, second fold) |
| `xargs ruff check` · `xargs git show` · `xargs git add` · `echo git commit \| xargs` · `caffeinate -i make test` · `watch -n 5 git status` · `script -q /dev/null make test` | 0/0/0 | 0/0/0 |
| `"git commit -qam crash; false && " + "xargs "*1000 + "bash do.sh"` (6 KB) | 01606115: **exit 1** (RecursionError; the commit ran) | 0/2/0 |
| `"xargs "*1000 + "git commit -am x"` | 01606115: exit 1 | 2/2/2 |
| `sudo bash do.sh` (out of scope) | 0/0/0 | 0/0/0 |
| 1000-deep `$( )` around `git commit` | RecursionError | 2/2/2, names the direct route |
| 40-deep `$( )` around PROSE (`echo $(echo … commit message)`) | 0/0/0 | 2/2/2 (accepted, see M1) |
| 40-deep `bash -c "$( )"` around `./do.sh` | 0/2/0 | 0/2/0, names the bound and `record` |

Every dirty-tree block above names `@ponytail-review` and the `record`
command; every 2/2/2 names "run the git command directly".

## Critique (01606115) disposition

| finding | disposition |
|---|---|
| **B1** xargs lets a command supplied on stdin through (eight shapes, four executed to a real commit) | **Fixed** in the one xargs branch, now part of the command-position loop (item 3). Every critique row refuses 2/2/2 through the real CLI (`test_a_command_xargs_takes_from_stdin_is_refused`, 27 shapes, three trees). Freed forms stay free: `xargs grep -n commit`, `xargs ruff check`, `xargs git show`, `xargs git add`, `xargs git diff`, bare `xargs`; `xargs bash` stays gated. |
| **B2** RecursionError at ~1000 `xargs` → exit 1 → the preceding commit ran | **Fixed** twice: xargs is consumed by the loop (no recursion; the critique's 6 KB input, `xargs -I{}`×1000, `xargs env`×3000, `busybox xargs`×3000 all decide 0/2/0; `xargs`×1000 + `git commit` refuses), and the hook now exits 2 on ANY unexpected exception (item 3c). Real subprocess entrypoint on a dirty temp repo: exit 2. (`find` is no longer read into at all, second fold.) |
| **I1** shell keywords (`! cmd`, `if/then`, `while/for … do`) | **Out of scope; file a follow-up issue** (below). |
| **I2** same-class wrappers: caffeinate, script, watch, ionice, chrt, taskset, `find -exec bash`, `xargs -J % bash %` | **Fixed** here (items 3a, 3b; the `-J` value option). `xargs sudo bash` / `sudo bash do.sh` stay out of scope (another user). |
| **I3** `$(cat do.sh)` at command position, `echo $(bash do.sh)`, `function f { …; }; f`, interpreter `-c/-e` | **Out of scope; file follow-up issues** (below). |
| **M1** 40-deep `$( )` around prose now refuses 2/2/2 | **Accepted** (operator decision): nobody nests 40 deep; past the bound a trigger word refuses and names the direct route. The notes no longer claim the bound only makes the hook decide -- it also refuses this contrived prose. |
| D2 / D3 (xargs-commit refusal, bound 32) | Agreed by the critique; unchanged. |

One consequence the operator should know: `xargs -I{} sh -c 'wc -l {}'`
and `xargs -I {} bash -c 'echo {}'` were 0/0/0 on main and at 01606115
(one was listed as an ordinary program in this branch's own test). They
are now 0/2/0 (gated, cleared by `record`; refused only when the line
also names a guarded verb). That is the "a `-c` script containing the
placeholder" rule, and it is a real path: `echo 'x; git commit -qam
injected' | xargs -I{} bash -c 'echo {}'` committed in a throwaway
repository. The test entry moved from never-gated to gated.

## Recritique (454e9cde) disposition

The recritique (`find` parsing only) found seven `find` shapes that
exited 0 at 454e9cde on a dirty unreviewed tree (five ran to a real
commit under bash and zsh) and that main refused 2/2/2. The second fold
then checked the recritique's unrun items 2-4 through the real CLI entry
(subprocess, three throwaway repositories) and found one more class.

| finding | disposition |
|---|---|
| **B1** clause-by-clause `find` reads only literal text: `! -exec` (also `\!`, `'!'`), `E=-exec; find t $E git commit`, `$(echo -exec)`, `{-exec,git}`, `gi{}` (find substitutes `{}` inside a word), the GNU `,` operator, an expansion-produced `;` (`$'\x3b'`, `$(printf ';')`, `$S`) | **Reverted** (operator decision): `_classify_find` and the "a segment opening with an option and holding `-exec` is find's" rule are gone; `find` is back in `_EXEC_WRAPPERS` as on main. All sixteen shapes (the seven, their variants and the fold's own clause cases) refuse 2/2/2 (`test_find_reaching_a_guarded_verb_is_refused_on_every_tree`). Parsing expansions safely is not tractable. `find … -exec bash {} \;` stays gated through the command-position walker. |
| Accepted over-refusal | `find . -name '*.py' -exec grep -n commit {} +` is refused 2/2/2, as on main (`test_find_naming_a_verb_is_refused_as_on_main`). Use `git grep` or `rg`. `find . -exec true \; ; -x && git commit` is 2/2/2 again (454e9cde: 0/2/0; main 2/2/2). |
| **New (item 2)** a clustered short option put its VALUE where the command word is: `watch -dn 1 git commit`, `watch -xn 1 …`, `ionice -tc 3 …`, `caffeinate -it 5 …`, `script -qc 'git commit' /dev/null`, `script -qec …`, `script -qc'…'`, `time -po out git commit`, `xargs -0n 1 git commit` (and each with `bash do.sh`) | **Fixed** (item 3d): 0/0/0 at 454e9cde, now 0/2/0 (a verb behind `xargs -0n 1` is 2/2/2). `stdbuf -eo L git commit` and `timeout -ks 9 5 git commit` stay 0/0/0 on purpose: getopt reads `-eo` as `-e o` and `-ks` as `-k s`, so the program really run is `L` / `5`. |
| Item 2, the listed forms | `caffeinate -i -s -t 5`, `ionice -c 3 -n 7`, `ionice -t`, `chrt -f 1`, `chrt --rr 1`, `taskset -c 0`, `taskset 0x1`, `script -q /dev/null`, `script -q -c '…' /dev/null`, `script -qc '…' /dev/null` (fixed above), `watch -n 1`, `watch -x`, `watch --`, each before `git commit` and before `bash do.sh`: 0/2/0. None is allowed on the dirty tree. |
| Item 3, fail-closed | The critique's 6 KB input exits 2 on the dirty tree (0/2/0). Not refused, 0/0/0: `time make test`, `stdbuf -o0 pytest -q`, `xargs ruff check`, `xargs git show`, `xargs git add`, `time git status`, `echo please commit the review notes and push later`. |
| Item 4, find after the revert | Every r1 row matches main except the two shell rows, which are gated (0/2/0) where main allowed them. |

## Follow-up issues to file (not implemented here)

1. **Shell keywords hide a command** (critique I1): `! git commit -am x`,
   `if true; then git commit -am x; fi`, `while … do …; done`,
   `for … do …; done` are 0/0/0 on main and here (`!` and `if` really
   commit). Treat reserved words (`! if then elif else fi while until
   do done for select time`) as segment punctuation in the
   command-position walker, like INFRA-468 does for `{ }`.
2. **Functions**: `function f { git commit -am x; }; f` (really commits)
   and `f(){ bash do.sh; }; f` are 0/0/0; the body is never read.
3. **Substitution at command position / in arguments**: `$(cat do.sh)`
   runs the file's text (really commits); `echo $(bash do.sh)` and
   `x=$(bash do.sh)` never gate the shell inside the substitution.
4. **Interpreters**: `python3 -c "…os.system('git commit …')"`,
   `perl -e`, `node -e`, `ruby -e` are 0/0/0 even with a literal verb in
   the text. Recommendation: gate interpreter `-c/-e` as OPAQUE (never
   refuse) -- an operator decision.

Open siblings, unchanged by this issue: **INFRA-468** (brace groups
`{ …; }`) and **INFRA-464** (`env -S` / `env -C`).

## Tests

New in `tests/test_review_gate.py` (real CLI, three trees):
`test_a_shell_behind_time_setsid_stdbuf_busybox_or_xargs_is_gated`,
`test_a_verb_behind_time_setsid_stdbuf_or_busybox_is_gated`,
`test_an_ordinary_program_behind_those_wrappers_is_never_gated`,
`test_nesting_past_the_bound_still_decides`; `xargs git commit` and
`xargs bash -c 'git commit'` added to
`test_unprovable_shapes_that_reach_git_still_fail_closed`.
Critique (01606115) fold, same file: `WRAPPED_SHELL_FORMS` gains the I2
shapes and the `-I{}` script forms; the verb test gains chrt, taskset,
caffeinate, ionice, watch, `watch -x`, script; `WRAPPED_ORDINARY` gains
the everyday negatives (`xargs ruff check`, `xargs git show`, `xargs git
add`, `time git status`, `find -exec grep`, `watch -n 5 git status`, …).
New: `test_a_command_xargs_takes_from_stdin_is_refused` (B1),
`test_a_long_xargs_chain_decides_without_recursion` (B2, the critique's
exact 6 KB input and the chains),
`test_an_unexpected_classifier_error_fails_closed` (any exception →
exit 2).
Second fold: `test_every_find_clause_is_classified` became
`test_find_reaching_a_guarded_verb_is_refused_on_every_tree` (16 shapes,
three trees) plus `test_find_naming_a_verb_is_refused_as_on_main`;
`find -exec grep` left `WRAPPED_ORDINARY`; the wrapper and cluster forms
joined `WRAPPED_SHELL_FORMS`, the verb test and `XARGS_FROM_STDIN`.
With the 454e9cde guard swapped in (everything else at 8b319d74), 5 of
the file's tests fail: `caffeinate -it 5 bash do.sh` and `caffeinate -it
5 git commit` exit 0 dirty, `xargs -0n 1 git commit -am x` exits 0, the
find test fails on `! -exec` (every shape in it exited 0 there through
the CLI probe), and `find -exec grep -n commit` exits 0.
With the 01606115 guard swapped in, 6 of those fail (stdin shape exits
0; RecursionError; caffeinate shell exits 0 dirty; `caffeinate git
commit` refused clean; `find -exec grep` refused clean);
`test_every_find_clause_is_classified` passes there too (find was a
blanket refusal).
`tests/test_codex_ponytail_guard.py`: the assertion that `time bash
do.sh` / `setsid bash do.sh` are *outside* the gate (the decision this
issue reverses) is narrowed to `sudo bash do.sh`.

All four new tests fail with the merged-main guard swapped back in
(`git show origin/main:…/codex_ponytail_guard.py`): `echo do.sh | xargs
bash` exits 0 dirty; `time git push` exits 2 clean; `xargs grep -n
commit` exits 2 clean; RecursionError.

Suite (`test_review_gate`, `test_codex_ponytail_guard`,
`test_command_surface_names`, `test_claude`, `test_cli`), second fold
at 8b319d74: 980 passed, 2 failed — the two known pre-existing `test_cli` failures
(`title_only_suffix_change`, `genuine_mismatch_after_partial_settlement`).
`ruff check` clean on changed files; no file was reformatted.

## Operator decisions surfaced

* **`xargs bash -c 'git commit …'` stays refused** (2/2/2), not gated.
  The verb runs here, but xargs appends stdin to it; the recommendation
  is the simpler rule "a guarded verb behind xargs is refused", which is
  what `xargs git commit` already does and the acceptance keeps.
* **`time git push` is now gated, not refused.** This follows the
  issue's scope (`git commit` behind these wrappers → gated) and removes
  a refusal with no clearing command.
* **Nesting bound 32.** Real commands nest 2–3 levels. Past the bound
  the hook still decides; the one side effect is M1 (40-deep `$( )`
  around prose refuses), accepted.

Siblings INFRA-464 (`env -C/-S`) and INFRA-468 (brace groups) are not
merged; nothing here touches `env` options or `{ }`.
