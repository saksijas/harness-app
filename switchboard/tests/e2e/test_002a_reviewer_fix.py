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
4. a refused fix writes a commit, a ref or an event, loses the verdict, or
   is lost: it must reach the builder as an ordinary finding;
5. with the setting off, a fix is built;
6. an `approve` verdict carries a fix in.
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
FINDINGS = [{"severity": "Important", "path": "app/login.py", "line": 2,
             "text": "login() accepts any password."}]  # fmt: skip


def verdict(patch: str, kind: str = "changes") -> dict:
    return {
        "kind": kind, "text": "login() accepts any password.", "findings": FINDINGS,
        "fix": {"patch": patch, "note": "check the password", "findings": [1]},
    }  # fmt: skip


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
        # 1 refused: a file outside the change. No commit, ref or event; the
        # fix goes to the builder as an ordinary finding.
        said = w.agents.tool(r, "verdict", verdict(OUTSIDE))
        why = "README.md is not in the reviewed change"
        assert f"Core did not apply your fix: {why}" in said
        assert fix_lines(w, t) == [reviewer_fix.refused_line(
            r, {"findings": [1], "note": "check the password"}, why)]  # fmt: skip
        assert keep_refs(w, b) == [] and w.events(kind=reviewer_fix.EVENT) == []
        w.record("1 a fix outside the change: refused, to the builder as a finding",
                 told=said.split("Core did not", 1)[1],
                 line=fix_lines(w, t)[0])  # fmt: skip

        # 1b an approve carries no fix in
        said = w.agents.tool(r, "verdict", verdict(PATCH, kind="approve"))
        assert "a fix rides only a `changes` verdict" in said
        assert keep_refs(w, b) == [] and w.events(kind=reviewer_fix.EVENT) == []
        w.record("1b an approve's fix: refused", told=said.split("Core did not", 1)[1])

        # 2 in bounds: one labelled commit on the reviewed head, for the builder
        said = w.agents.tool(r, "verdict", verdict(PATCH))
        (ev,) = w.events(kind=reviewer_fix.EVENT)
        commit = ev["commit"]
        assert ev["build_agent"] == b and ev["head"] == head and ev["lines"] == 2
        assert ev["findings"] == [1]
        assert f"Core built your fix as commit {commit[:12]} for {b}" in said
        line = fix_lines(w, t)[-1]
        assert line == reviewer_fix.line(r, b, head, commit, reviewer_fix.Parsed(
            ("app/login.py",), 2))  # fmt: skip
        assert git("rev-parse", f"{commit}^", cwd=w.worktree(b)) == head
        message = git("log", "-1", "--format=%an|%B", commit, cwd=w.worktree(b))
        assert message.startswith("Switchboard reviewer-fix|reviewer-fix: 1\n\n")
        assert "check the password" in message
        assert f"Reviewer-Fix: {r}" in message and f"Reviewed-Head: {head}" in message
        assert keep_refs(w, b) == [f"{reviewer_fix.REF_PREFIX}{r}/{commit[:12]}"]
        # Core wrote nothing in the builder's worktree
        assert w.agents.head(b) == head
        assert git("status", "--porcelain", cwd=w.worktree(b)) == ""
        # the commit's id holds the agent ids, which vary per run
        masked = (
            line.replace(commit, "<fix>")
            .replace(commit[:12], "<fix>")
            .replace(head[:12], "<head>")
        )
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
        said = w.agents.tool(r, "verdict", verdict(PATCH))
        assert f"Core did not apply your fix: {reviewer_fix.OFF}" in said
        assert fix_lines(w, t) == [] and keep_refs(w, b) == []
        assert any(x.startswith(f"{r} review: changes") for x in w.rows(
            "SELECT text FROM notebook_entries WHERE task_id = ?", t
        ) for x in [x["text"]])  # fmt: skip
        w.record("1 off: the verdict only", told=said.split("Core did not", 1)[1])
        write_world_artifact(w, ARTIFACT, "off")
    finally:
        w.stop()
