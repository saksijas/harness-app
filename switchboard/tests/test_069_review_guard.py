"""069: the loop guard's diff parse in isolation (the rest is end to end,
tests/e2e/test_069_review_loop_guard.py).

Ways it can fail, written first: a renamed file is judged unchanged under its
old name; a removed line that starts with "-- " is read as a file header; a
pure deletion hunk (`+c,0`) gives no range."""

from switchboard.compose import review_guard as rg

DIFF = """diff --git a/app/old.py b/app/new.py
similarity index 90%
rename from app/old.py
rename to app/new.py
--- a/app/old.py
+++ b/app/new.py
@@ -3 +3 @@ def f():
--- not a header
+++ not a header either
@@ -9,2 +8,0 @@
-x
-y
"""


def test_renames_headers_and_deletions():
    d = rg.parse_diff(DIFF)
    assert d.ranges == {"app/old.py": [(3, 3), (8, 8)], "app/new.py": [(3, 3), (8, 8)]}
    assert "-- not a header" in d.changed and "++ not a header either" in d.changed
    f = {"severity": "Minor", "path": "app/old.py", "line": 30, "text": "a nit"}
    assert rg.verdict(f, d, []) == "declined"
    assert rg.verdict({**f, "line": 12}, d, []) == "changed"
