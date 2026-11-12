"""086 T3: compose/plan_scope in isolation (a pure system, AGENTS.md).

Ways it could fail, written before the code (spec §3):
1. A file the plan names is flagged: the plan wrote it relative to a
   subproject (`src/x.ts` for `switchboard/web-ui/src/x.ts`), with a `:line`
   or `:line-line` suffix, with `./`, or as a folder or a glob.
2. A suffix matches inside a component (`a.py` covering `data.py`), so a file
   the plan never named is not flagged.
3. A too-broad pattern (`*`, `**`, `/`, a one-letter top-level folder)
   covers everything, so nothing is ever flagged.
4. Prose is read as paths: a URL, a sentence, a call, an absolute path.
5. Hostile text: a glob built to backtrack, a huge plan, thousands of
   patterns, a pattern with many wildcards, a very long token.
6. Generated churn (lockfiles, openapi.json, schema.d.ts, tokens.md,
   artifacts, screenshots) is flagged on every task.
7. The cache grows without bound, or serves one blob's scope for another.
"""

import time

import pytest

from switchboard.compose import plan_scope as ps


def scope(*tokens: str):
    return ps.extract(" ".join(f"`{t}`" for t in tokens))


def flagged(s, *paths: str) -> list[str]:
    return [p for p in paths if ps.outside(s, p)]


def test_named_files_are_in_scope_by_suffix_line_and_dot():  # 1
    s = scope("src/x.ts", "./docs/a.md:12", "lib/b.py:3-9", "c/d.py:4:2", "e.toml")
    assert (
        flagged(
            s,
            "switchboard/web-ui/src/x.ts",
            "src/x.ts",
            "docs/a.md",
            "pkg/lib/b.py",
            "c/d.py",
            "deep/e.toml",
        )
        == []
    )
    assert flagged(s, "src/y.ts", "x.ts", "web-ui/srcx.ts", "docs/a.md.bak") == [
        "src/y.ts",
        "x.ts",
        "web-ui/srcx.ts",
        "docs/a.md.bak",
    ]


def test_suffix_only_on_a_component_boundary():  # 2
    s = scope("a.py", "web/x.ts")
    assert flagged(s, "data.py", "src/a.py", "a.py", "myweb/x.ts", "s/web/x.ts") == [
        "data.py",
        "myweb/x.ts",
    ]


def test_folders_and_globs():  # 1
    s = scope("docs/", "src/components", "web-ui/src/**/*.test.tsx", "styles/*.css")
    assert (
        flagged(
            s,
            "docs/x.md",
            "a/docs/deep/y.md",
            "src/components/A.tsx",
            "switchboard/web-ui/src/pages/x/A.test.tsx",
            "web-ui/src/A.test.tsx",
            "styles/a.css",
        )
        == []
    )
    assert flagged(
        s,
        "mydocs/x.md",
        "docs",  # the folder itself is not a file in it
        "web-ui/src/A.tsx",
        "src/component/A.tsx",
        "a.cssx",
    ) == ["mydocs/x.md", "docs", "web-ui/src/A.tsx", "src/component/A.tsx", "a.cssx"]


@pytest.mark.parametrize(
    ("token", "kept"),
    [
        ("*.py", None),  # every file of a kind (R19's `*`, widened)
        ("**/*.py", None),
        ("**/*.d.ts", None),
        ("*/*.py", None),
        ("src/*.py", "src/*.py"),
        ("src/a.py#L12", "src/a.py"),
        ("src/a.py#L12-L30", "src/a.py"),
        ("src/a.py:12:5-9", "src/a.py"),
        ("src/a.py.", "src/a.py"),
        ("src/a.py,", "src/a.py"),
        ("(src/a.py)", None),  # a leading bracket is not stripped
        ("src/a.py):", "src/a.py"),
        ("docs/;", "docs/"),
        ("Makefile", "Makefile"),
        ("Dockerfile", "Dockerfile"),
        ("README", "README"),
        ("LICENSE", "LICENSE"),
        ("Readme", None),  # only the known names, as written
    ],
)
def test_pattern_table(token, kept):  # 1, 3, 4
    assert ps._pattern(token) == kept


def test_bare_names_are_files_not_folders():  # 1, 2
    s = scope("Makefile", "LICENSE")
    assert s.files == {"Makefile", "LICENSE"} and s.folders == set()
    assert flagged(s, "Makefile", "sub/Makefile", "Makefile/x.py", "LICENSE.md") == [
        "Makefile/x.py",
        "LICENSE.md",
    ]


def test_broad_patterns_are_dropped():  # 3
    s = scope("*", "**", "/", "**/*", "*/", "a/", "x/**")
    assert s.patterns == 0
    assert flagged(s, "src/b.py") == ["src/b.py"]
    assert scope("ab/").folders == {"ab"}  # two letters is a real folder


def test_prose_is_not_a_path():  # 4
    s = scope(
        "https://example.com/a.py",
        "mailto:x@y.z",
        "records.agent(...).task_id",
        "/etc/passwd",
        "~/notes.md",
        "../up.py",
        "a/../b.py",
        "plan_approved_at",
        "1.2.3",
        "a//b.py",
        "a**b/c.py",
        "x***.py",
    )
    assert s.patterns == 0, s


def test_bounds_on_hostile_text():  # 5
    # a backtracking-shaped glob against a long path finishes quickly
    s = scope("*a*a*a*a")
    path = "/".join(["a" * 60 + "b"] * 30)
    start = time.perf_counter()
    assert ps.outside(s, path) is True
    s2 = scope("**/a/**/a/**/a/**/b.py")
    assert ps.outside(s2, "/".join(["a"] * 200) + "/c.py") is True
    assert time.perf_counter() - start < 0.05

    # a deep path against deep folders and files: bounded by the plan's depth
    deep = scope(
        *(f"{'/'.join(['a'] * 31)}/f{i}/" for i in range(250)),
        *(f"{'/'.join(['a'] * 31)}/g{i}.py" for i in range(250)),
    )
    assert deep.depth == 32
    start = time.perf_counter()
    assert ps.outside(deep, "/".join(["a"] * 255) + "/x.py") is True
    assert ps.outside(deep, "/".join(["a"] * 2000) + "/x.py") is True  # past 256
    assert ps.outside(deep, "/".join(["a"] * 40) + "/f7/x.py") is False
    assert time.perf_counter() - start < 0.05
    assert scope("/".join(["d"] * 33) + ".py").patterns == 0  # over 32 parts
    # many hostile globs over a deep path: the cell budget stops the work
    globs = scope(*(f"**/a/**/a/**/{i}*" for i in range(500)))
    start = time.perf_counter()
    assert ps.outside(globs, "/".join(["a"] * 255) + "/9x") is False
    assert ps.outside(globs, "/".join(["a"] * 255) + "/zz") is True
    # every glob past its anchor: the budget runs out, the file is flagged
    costly = scope(*(f"**/b{i}/**/a/*" for i in range(500)))
    path = "/".join(["a"] * 250 + ["b499", "a", "x"])
    assert ps.outside(costly, path) is True  # b499 matches, but too late
    assert ps.outside(scope("**/b499/**/a/*"), path) is False
    assert time.perf_counter() - start < 0.2

    assert scope("*a*b*c*d*e.py").patterns == 0  # five wildcards
    assert scope("src/" + "x" * 200 + ".py").patterns == 0  # over 200 chars
    many = " ".join(f"`d/f{i}.py`" for i in range(2000))
    assert ps.extract(many).patterns == ps.MAX_PATTERNS
    assert ps.outside(ps.extract(many), "d/f499.py") is False
    assert ps.outside(ps.extract(many), "d/f500.py") is True
    # past 1 MiB nothing is read
    big = "x" * ps.MAX_TEXT + " `late/file.py`"
    assert ps.extract(big).patterns == 0
    start = time.perf_counter()
    ps.extract("`" + "a" * 3_000_000 + " " + "`b " * 100_000)
    assert time.perf_counter() - start < 2


def test_generated_churn_is_never_flagged():  # 6
    s = scope()
    assert flagged(
        s,
        "pnpm-lock.yaml",
        "switchboard/web-ui/pnpm-lock.yaml",
        "uv.lock",
        "package-lock.json",
        "switchboard/web-ui/openapi.json",
        "openapi.json",
        "web-ui/src/api/schema.d.ts",
        "switchboard/web-ui/docs/tokens.md",
        "switchboard/tests/e2e/artifacts/changes_086.e2e.json",
        "web-ui/e2e/__screenshots__/086/a.png",
        "src/b.py",
        "docs/tokens.mdx",
    ) == ["src/b.py", "docs/tokens.mdx"]


def test_cache_is_bounded_and_keyed_by_blob():  # 7
    ps.forget_cache()
    a = ps.scope_for("blob-a", "`a.py`")
    assert ps.scope_for("blob-a", "`other.py`") is a  # the blob is the key
    for i in range(ps.CACHE_SIZE + 5):
        ps.scope_for(f"b{i}", f"`f{i}.py`")
    assert len(ps._CACHE) == ps.CACHE_SIZE
    assert "blob-a" not in ps._CACHE
    ps.forget_cache()
