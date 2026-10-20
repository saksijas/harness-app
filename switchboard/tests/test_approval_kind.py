"""The approval cards' kind label (runtimes/approval_kind.py): Core's own
words for what a permission request needs, never the agent's or a model's.

Failure modes written down before the code:
1. a chain is labelled by its first (or last) part, not its most dangerous
   one: `cat a && curl x`, `ls; rm -rf ..`, `pytest || ssh host`;
2. separators hidden from a naive split: `|`, `||`, `&`, `;`, a newline,
   `|&`, and operators glued to words (`cat a;curl x`);
3. quoting fools the parser: an operator inside quotes splits a word
   (`grep "a && b" f` is one read), or a quoted program name hides one
   (`"curl" x`, `c'url' x`);
4. expansion makes the target unknowable and is still called a read:
   `$(...)`, backticks, `$VAR`, `<(...)`, `eval`, `bash -c`, `sh -c`;
5. a write hides in a read program: `>`/`>>` redirection, `tee`, `sort -o`,
   `find -delete`/`-exec`, `sed -i`, `git branch <name>`, `uniq a b`,
   `tree -o`, `--output=`;
6. a path leaves the worktree and is not called "outside": an absolute
   path, `..` that climbs out, `~`, `cd /` then a relative read, `git -C
   /x`, an option value `--file=/etc/x`, `<` from an outside file, a
   symlink-free lexical climb (`a/../../x`);
7. a known program run through a wrapper or path loses its label:
   `/usr/bin/curl`, `env curl`, `xargs rm`, `timeout 5 curl`, `CI=1 curl`;
8. network spelled differently: `git push`, `npm install`, `pip install`,
   `uv add`, `npx x`, `gh pr list`, a URL argument;
9. an unknown program or an unparsable command is called a read (it must
   be "runs a command");
10. non-Bash tools: Read/Glob/Grep outside the worktree, an Edit/Write of
    `.git/` or `.claude/` or outside, WebFetch/WebSearch, a Skill or an MCP
    tool get a wrong label;
11. malformed input (a non-dict, a non-string command) raises instead of
    "runs a command".
"""

from pathlib import Path

import pytest

from switchboard.runtimes.approval_kind import LABELS, classify, classify_command

WT = Path("/work/wt")


def k(command: str, cwd: Path | None = WT) -> str:
    return classify_command(command, cwd)


@pytest.mark.parametrize(
    "command",
    [
        "cat docs/ledger.md",
        "ls -la src",
        "git log --oneline -5",
        "git status && git diff --stat",
        "rg -n TODO src | head -20",
        'grep -n "a && b" src/x.py',
        "grep -n 'x; curl y' src/x.py",
        "find . -name '*.py' | wc -l",
        "cat a.txt 2>/dev/null || true",
        "head -50 README.md; tail -n 5 CHANGELOG.md",
        "sed -n '1,40p' src/app.py",
        "cd src && ls",
        "wc -l < src/app.py",
        "git show HEAD:src/app.py",
        "git branch --show-current",
        f"cat {WT}/src/a.py",
        "jq .name package.json",
        "tree -L 2 src",
        "sort src/names.txt | uniq -c",
    ],
)
def test_reads(command: str) -> None:
    assert k(command) == "read", command


@pytest.mark.parametrize(
    "command",
    [
        "rm -f build/out.txt",
        "mkdir -p build && touch build/x",
        "echo hi > notes.txt",
        "cat a >> b",
        "git add -A && git commit -m wip",
        "sed -i 's/a/b/' src/x.py",
        "ls | tee files.txt",
        "sort -o out.txt names.txt",
        "find . -name '*.pyc' -delete",
        "git branch feature-x",
        "uniq in.txt out.txt",
        "git diff --output=patch.diff",
        "mv a.txt b.txt",
    ],
)
def test_edits(command: str) -> None:
    assert k(command) == "edit", command


@pytest.mark.parametrize(
    "command",
    [
        "uv run pytest -q",
        "pytest tests/test_a.py",
        "npm test",
        "npm run build",
        "make check",
        "python scripts/gen.py",
        "./run_tests.sh",
        "cargo test",
        "go test ./...",
        "uv run pytest -q && ruff check .",
        "cat a && pytest",
        "CI=1 pytest",
        "timeout 60 pytest -x",
        "find . -name '*.py' -exec wc -l {} +",
        "bash scripts/check.sh",
    ],
)
def test_runs_code(command: str) -> None:
    assert k(command) == "run", command


@pytest.mark.parametrize(
    "command",
    [
        "curl -s https://x.example",
        "wget https://x.example/a",
        "cat a && curl x.example",
        "pytest || ssh host",
        "git push origin HEAD",
        "git fetch -q origin",
        "npm install",
        "pip install requests",
        "uv add httpx",
        "npx prettier .",
        "gh pr list",
        "/usr/bin/curl x",
        "env curl x",
        "timeout 5 curl x",
        "CI=1 curl x",
        '"curl" x',
        "c'url' x",
        "cat a;curl x",
        "ls\ncurl x",
        "python fetch.py https://x.example/data",
    ],
)
def test_network(command: str) -> None:
    assert k(command) == "network", command


@pytest.mark.parametrize(
    "command",
    [
        "cat /etc/passwd",
        "ls ../..",
        "cat src/../../other/secret",
        "cat ~/.ssh/id_ed25519",
        "cd / && cat etc/passwd",
        "git -C /tmp/other log",
        "grep --file=/etc/x a",
        "wc -l < /etc/hosts",
        "rm -rf ..",
        "ls; rm -rf ../x",
        "sudo ls",
        "cp src/a.py /tmp/a.py",
        "echo x > /tmp/out",
        "touch .git/hooks/pre-commit",
        "docker ps",
        "curl x && cat /etc/passwd",
    ],
)
def test_outside(command: str) -> None:
    assert k(command) == "outside", command


@pytest.mark.parametrize(
    "command",
    [
        "cat $(git ls-files)",
        "cat `ls`",
        "cat $HOME/x",
        'cat "$FILE"',
        "diff <(ls a) <(ls b)",
        "eval ls",
        "bash -c 'ls'",
        "sh -c ls",
        "frobnicate --all",
        "cat 'unterminated",
        "",
        "xargs ls < files.txt",
        "cat .*/x",
        "(cd src && ls)",
        "awk '{print $1}' a.txt",
        "cat <<EOF\nx\nEOF",
    ],
)
def test_unsure_says_runs_a_command(command: str) -> None:
    got = k(command)
    assert got == "command", (command, got)


def test_a_chain_counts_as_its_most_dangerous_part() -> None:
    assert k("cat a && rm b") == "edit"
    assert k("rm b && pytest") == "run"
    assert k("pytest && frobnicate") == "command"
    assert k("frobnicate && curl x") == "network"
    assert k("curl x && cat /etc/passwd") == "outside"
    assert k("cat /etc/passwd && cat a") == "outside"
    # an expansion makes it unsure, but never hides a known danger
    assert k("curl x $(y)") == "network"
    assert k("cat /etc/x $(y)") == "outside"
    assert k("cat a && $(y)") == "command"


def test_without_a_worktree_absolute_paths_are_outside() -> None:
    assert k("cat src/a.py", None) == "read"
    assert k("cat /work/wt/src/a.py", None) == "outside"
    assert k("cat a/../../b", None) == "outside"


def test_a_symlink_out_of_the_worktree_is_outside(tmp_path: Path) -> None:
    wt = tmp_path / "wt"
    (wt / "src").mkdir(parents=True)
    (wt / "root").symlink_to("/")
    assert classify_command("cat src/a.py", wt) == "read"
    assert classify_command("cat root/etc/passwd", wt) == "outside"


def test_tools(tmp_path: Path) -> None:
    def c(tool: str, data: object) -> str:
        return classify(tool, data, tmp_path)

    assert c("Read", {"file_path": str(tmp_path / "a.py")}) == "read"
    assert c("Read", {"file_path": "/etc/passwd"}) == "outside"
    assert c("Read", {"file_path": "~/.ssh/id"}) == "outside"
    assert c("Grep", {"pattern": "x", "path": "src"}) == "read"
    assert c("Glob", {"pattern": "../**/*.py"}) == "outside"
    assert c("Edit", {"file_path": "src/a.py"}) == "edit"
    assert c("Write", {"file_path": "/etc/hosts"}) == "outside"
    assert c("Write", {"file_path": ".git/hooks/pre-commit"}) == "outside"
    assert c("Edit", {"file_path": ".claude/settings.json"}) == "outside"
    assert c("Edit", {}) == "command"
    assert c("WebFetch", {"url": "https://x"}) == "network"
    assert c("WebSearch", {"query": "x"}) == "network"
    assert c("Skill", {"skill": "deploy"}) == "command"
    assert c("mcp__linear__create_issue", {"title": "x"}) == "command"
    assert c("Bash", {"command": "cat a"}) == "read"
    assert c("BashOutput", {"bash_id": "1"}) == "run"


def test_malformed_input_never_raises() -> None:
    assert classify("Bash", None, WT) == "command"
    assert classify("Bash", {"command": 5}, WT) == "command"
    assert classify("Read", "x", WT) == "command"
    assert classify("", {}, WT) == "command"
    assert k("cat a\x00b") == "command"


def test_labels_are_cores_plain_words() -> None:
    assert LABELS == {
        "read": "reads code",
        "edit": "edits files in its workspace",
        "run": "runs code (tests, builds)",
        "network": "network",
        "outside": "outside its workspace",
        "command": "runs a command",
        # Connectors Task 5
        "connector_write": "writes to a connected workspace (Linear, Notion, ...)",
    }
