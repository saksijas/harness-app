"""002a reviewer-fix end to end (spec 2026-11-10-071 D10, D11): a composed
task's review agent on the real daemon (ComposeWorld) sends a verdict with a
small `fix`; Core builds it as a labelled commit on the reviewed head, and
the idle builder fast-forwards to it in its own worktree.

Ways it can fail, written before the code:
1. the reviewer's fix lands in a worktree without the builder (Core or the
   reviewer writes files: the 015 and M4S rules broken);
2. the commit is not on the reviewed head, or carries no label;
3. a fix outside the bounds (a file outside the change, too many lines, a
   new file, agent config) is built;
4. a refused fix writes something (an event, a ref, a notebook line), or
   loses the verdict;
5. with the setting off, a fix is built.
"""

from switchboard.compose import reviewer_fix
from tests.e2e.compose_harness import ComposeWorld
from tests.e2e.m4_harness import git, write_world_artifact

ARTIFACT = "reviewer_fix"
FILES = {"app/login.py": "def login(user, password):\n    return True\n"}
PATCH = (
    "--- a/app/login.py\n+++ b/app/login.py\n@@ -1,2 +1,2 @@\n"
    " def login(user, password):\n-    return True\n+    return check(user, password)\n"
)
OUTSIDE = PATCH.replace("app/login.py", "README.md")


def reviewed(w: ComposeWorld) -> tuple[str, str, str, str]:
    t = w.open_composed("Add login", "Add login, tested")
    b = w.spawn(t, "build", "claude")
    head = w.agents.commit(b, FILES)
    w.agents.idle(b, "built login")
    r = w.spawn(t, "review", "codex", checkout_ref=head)
    return t, b, r, head


def fix_lines(w: ComposeWorld, t: str) -> list[str]:
    rows = w.rows(
        "SELECT text FROM notebook_entries WHERE task_id = ? AND kind = 'core'"
        " ORDER BY seq",
        t,
    )
    return [r["text"] for r in rows if "reviewer-fix" in r["text"]]


def keep_refs(w: ComposeWorld, b: str) -> list[str]:
    """The keep-refs, read in the builder's worktree (it shares the repo's)."""
    out = git("for-each-ref", "--format=%(refname)", reviewer_fix.REF_PREFIX,
              cwd=w.worktree(b))  # fmt: skip
    return [x for x in out.splitlines() if x]


def test_fix_becomes_a_commit_the_builder_takes(tmp_path, monkeypatch):
    w = ComposeWorld(tmp_path, monkeypatch)
    w.edit_settings(review={"reviewer_fix": True})
    w.start()
    try:
        t, b, r, head = reviewed(w)
        # 1 refused: a file outside the change. The verdict stands; nothing else.
        said = w.agents.tool(r, "verdict", {
            "kind": "changes", "text": "login() accepts any password.",
            "fix": {"patch": OUTSIDE, "note": "check the password"},
        })  # fmt: skip
        assert "Core did not apply your fix: README.md is not in the reviewed" in said
        assert fix_lines(w, t) == [] and keep_refs(w, b) == []
        assert w.events(kind=reviewer_fix.EVENT) == []
        w.record("1 a fix outside the change: refused, nothing written",
                 told=said.split("Core did not", 1)[1])  # fmt: skip

        # 2 in bounds: one labelled commit on the reviewed head, for the builder
        said = w.agents.tool(r, "verdict", {
            "kind": "changes", "text": "login() accepts any password.",
            "fix": {"patch": PATCH, "note": "check the password"},
        })  # fmt: skip
        (ev,) = w.events(kind=reviewer_fix.EVENT)
        commit = ev["commit"]
        assert ev["build_agent"] == b and ev["head"] == head and ev["lines"] == 2
        assert f"Core built your fix as commit {commit[:12]} for {b}" in said
        (line,) = fix_lines(w, t)
        assert line == reviewer_fix.line(r, b, commit, reviewer_fix.Parsed(
            ("app/login.py",), 2))  # fmt: skip
        assert git("rev-parse", f"{commit}^", cwd=w.worktree(b)) == head
        message = git("log", "-1", "--format=%an|%B", commit, cwd=w.worktree(b))
        assert message.startswith("Switchboard reviewer-fix|reviewer-fix: check the")
        assert f"Reviewer-Fix: {r}" in message and f"Reviewed-Head: {head}" in message
        assert keep_refs(w, b) == [f"{reviewer_fix.REF_PREFIX}{r}/{commit[:12]}"]
        # Core wrote nothing in the builder's worktree
        assert w.agents.head(b) == head
        assert git("status", "--porcelain", cwd=w.worktree(b)) == ""
        # the commit's id holds the agent ids, which vary per run
        masked = line.replace(commit, "<fix>").replace(commit[:12], "<fix>")
        w.record("2 the fix: a labelled commit on the reviewed head",
                 event={k: ev[k] for k in ("files", "lines")}, line=masked)  # fmt: skip

        # 3 the builder fast-forwards its own worktree to it
        git("merge", "--ff-only", "-q", commit, cwd=w.worktree(b))
        assert w.agents.head(b) == commit
        text = (w.worktree(b) / "app/login.py").read_text()
        assert "return check(user, password)" in text
        w.record("3 the builder took it", head_is_fix=True)
        write_world_artifact(w, ARTIFACT, "on")
    finally:
        w.stop()


def test_setting_off_builds_nothing(tmp_path, monkeypatch):
    w = ComposeWorld(tmp_path, monkeypatch)
    w.start()
    try:
        t, b, r, _ = reviewed(w)
        said = w.agents.tool(r, "verdict", {
            "kind": "changes", "text": "login() accepts any password.",
            "fix": {"patch": PATCH, "note": "check the password"},
        })  # fmt: skip
        assert f"Core did not apply your fix: {reviewer_fix.OFF}" in said
        assert fix_lines(w, t) == [] and keep_refs(w, b) == []
        assert any(x.startswith(f"{r} review: changes") for x in w.rows(
            "SELECT text FROM notebook_entries WHERE task_id = ?", t
        ) for x in [x["text"]])  # fmt: skip
        w.record("1 off: the verdict only", told=said.split("Core did not", 1)[1])
        write_world_artifact(w, ARTIFACT, "off")
    finally:
        w.stop()
