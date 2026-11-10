"""059 agents unblock: a composed builder resolving conflicts on its PR branch
runs `git merge origin/main` / `--abort` / `--continue` / `git rebase`
locally, with no remote write. Those are not publishes.

Incident (2026-11-06, jo-loans): every form of `git merge` a composed build
agent tried was refused with AGENTS_NEVER_PUBLISH. Codex sends each command
as `/bin/zsh -lc '...'` (a shell given a string): the pair guard cannot read
it, and `publishes`' hidden-publish fallback counted the bare word `merge`
next to `git`. Only `gh pr merge` (or a merge through gh api) publishes.
"""

from switchboard.runtimes.policy import (
    AGENTS_NEVER_PUBLISH,
    CORE_PUBLISHES,
    decide,
    publishes,
)

LOCAL = (
    "git merge origin/main",
    "git merge --no-ff origin/main",
    "git merge --abort",
    "git merge --continue",
    "git rebase origin/main",
    "git rebase --continue",
    # Codex's shape: a shell given a string
    "/bin/zsh -lc 'git merge origin/main'",
    "/bin/zsh -lc 'git merge --no-ff origin/main'",
    "bash -lc 'git merge --abort'",
    "/bin/zsh -lc 'git merge --continue'",
    "/bin/zsh -lc 'git rebase origin/main'",
    # lines the guard cannot read for another reason
    "GIT_EDITOR=true git merge --continue",
    "git merge origin/main 2>&1 | tail -5; echo exit=$?",
    # Core's fetched ref by name, as by SHA (the Pair guard's refs/switchboard
    # deny made the name read as a hidden publish)
    "git merge refs/switchboard/fetch/branch/main",
    "git merge --no-ff refs/switchboard/fetch/branch/main",
    "git merge 3f2c9a1b7d4e5f60718293a4b5c6d7e8f9012345",
    "/bin/zsh -lc 'git merge refs/switchboard/fetch/branch/main'",
    # publish words inside a path or ref name are not publishes (2026-11-06,
    # ONE-1698: a read of Core's push ref was refused as a publish)
    "git log --oneline -8 refs/switchboard/push/sb/t_a9d1; git ls-tree -r"
    " --name-only refs/switchboard/push/sb/t_a9d1 | grep -E 'config-read|trial'",
    "git show refs/switchboard/push/sb/t_a9d1:apps/x/create/page.tsx | head",
    "git log --oneline main..refs/switchboard/push/sb/t_1 | wc -l",
    "cat docs/ready/notes.md | git hash-object --stdin",
    # 066: a publish word inside a quoted pattern or message is not a verb
    # (2026-11-06, ONE-1696: a read-only `git grep` of a regex was refused)
    "cd /x; m=refs/switchboard/fetch/branch/main; git grep -n -E"
    " \"sizerFormula\\.(create|upsert|update)|formulaPins\" $m -- packages | head",
    "git log --oneline | grep -E 'create|ready|push' | head",
    "git commit -qm 'docs: push scan note, ready for review'; git log -1",
    # commit heredoc: a heredoc fed to `git commit -F -` is the message
    # (2026-11-10, PR fix-ups agent: a message that said "push" was refused)
    "git add a.py && git commit -q -F - <<'EOF'\nPR fix-ups push without a plan"
    " approval\n\nCore creates the PR; the agent never runs git push.\nEOF",
    "git commit -F - <<EOF\nready to push\nEOF\ngit log -1",
    "git -C sub commit --file=- <<-'MSG'\n\tcreate the push note\n\tMSG",
)

PUBLISH = (
    "git push origin HEAD",
    "git push --force origin x",
    "gh pr merge 3 --squash",
    "gh pr create --fill",
    "/bin/zsh -lc 'git push origin HEAD'",
    "/bin/zsh -lc 'gh pr merge 3'",
    "bash -lc 'git merge origin/main && gh pr merge 3'",
    "GH_TOKEN=x gh pr merge 3",
    "git merge origin/main; git push origin HEAD",
    "git log -1 refs/switchboard/push/sb/t_1; git push origin HEAD",
    "/bin/zsh -lc 'cd apps/x && git push'",
    "bash -c \"git push origin HEAD\" ; echo done",
    "sh -c 'git '\"push\"' origin HEAD'",
    "x=1; GIT_DIR=.git git push origin HEAD | tail",
    # commit heredoc: only the message body is skipped
    "git commit -F - <<'EOF'\nmsg\nEOF\ngit push origin HEAD",
    "git commit -F - <<'EOF'; git push origin HEAD\nmsg\nEOF",
    "bash <<'EOF'\ngit push origin HEAD\nEOF",
    "cat <<'EOF' | sh\ngit push origin HEAD\nEOF",
    "git commit -m x <<'EOF'\ngit push origin HEAD\nEOF",
)


def test_local_merge_and_rebase_do_not_publish(tmp_path) -> None:
    for cmd in LOCAL:
        assert not publishes(cmd, tmp_path), cmd
        for kw in ({"compose_child": True}, {}):
            d = decide("Bash", {"command": cmd}, tmp_path, (), "build", **kw)
            assert d.reason not in (AGENTS_NEVER_PUBLISH, CORE_PUBLISHES), (cmd, d)


def test_push_and_gh_merge_still_publish(tmp_path) -> None:
    for cmd in PUBLISH:
        assert publishes(cmd, tmp_path), cmd
        d = decide("Bash", {"command": cmd}, tmp_path, (), "build", compose_child=True)
        assert (d.kind, d.reason) == ("deny", AGENTS_NEVER_PUBLISH), cmd
        d = decide("Bash", {"command": cmd}, tmp_path, (), "build")
        assert (d.kind, d.reason) == ("deny", CORE_PUBLISHES), cmd
