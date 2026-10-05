"""The stack review Markdown export (M4b Task 8, spec §10.3, ruling S5).

The export is text the operator pastes into a GitHub comment, so every value
Switchboard did not make (finding text, verdict summaries, notes, PR titles,
branch names, file paths, commit SHAs an agent named, persona labels) must
stay inert there. Only Switchboard-built `https://github.com/<slug>/pull/<n>`
links may be live.

Failure modes pinned here (written before the code):
1. a hostile value in any untrusted field renders live Markdown on GitHub:
   (a) a link `[x](https://evil)`, an image `![x](https://evil)`, an autolink
       `<https://evil>`, a raw URL `https://evil/...`, `www.evil...`, an email
       autolink, a `github.com/...` or `linear.app/...` URL;
   (b) an `@mention` (nobody may be pinged);
   (c) a `#123` or `GH-123` reference, or a Linear identifier `ENG-4242`
       (nothing may be cross-linked or closed);
   (d) raw HTML (`<img onerror>`, `<details>`, `<a href>`);
   (e) a backtick that closes a code span early, or a ``` that closes the
       fence around multi-line text;
   (f) a newline that forges a heading or list item in a single-line field;
   (g) a bare commit SHA in agent text (GitHub links it to a commit);
2. a link target other than a Switchboard-built pull URL appears (blob
   permalinks, commit and compare links stay URL builders for the API and
   are not live in the pasted text); a bad slug yields no link at all;
3. a stale snapshot's export does not start (after the header) with the
   stale block naming every changed PR; `unknown` has no line of its own;
4. `pr=12` renders anything but PR #12's section (no cross-stack, no notes);
5. a PR without a verdict does not say "Not reviewed in this snapshot";
6. the URL builders: a permalink not at the finding's SHA, a wrong anchor
   (`#L41-L58`, `#L7` for a one-line range, none without lines), an
   unquoted path (spaces, `#`, `?`, parentheses);
7. 500 findings exceed MAX_EXPORT, lose the truncation line, or the cut
   leaves a fence or a <details> open (the footer then renders as code);
8. the same rows give different bytes (golden file
   tests/golden/stack_export.md, rewritten only with
   SWITCHBOARD_UPDATE_ARTIFACTS=1);
9. no snapshot yet crashes instead of saying "Not started yet.";
10. an unfinished workflow is not flagged.
"""

import os
import re
from pathlib import Path

import pytest

from switchboard.workflow.stack import export as ex
from switchboard.workflow.stack.types import (
    Commit,
    FindingRow,
    SnapshotPrRow,
    SnapshotRow,
    StackReviewRow,
    StackView,
    StepVerdict,
)

ZWJ = "‍"
SLUG = "acme/widgets"
GOLDEN = Path(__file__).parent / "golden" / "stack_export.md"

H11, H12, H13 = "1" * 40, "2" * 40, "3" * 40
B0 = "0" * 40

# One string carrying every way to make GitHub Markdown live.
HOSTILE = (
    "see [click](https://evil.example/a) and ![px](https://evil.example/p.png) "
    "<https://evil.example/auto> https://evil.example/raw http://evil.example/h "
    "www.evil.example/w mail me@evil.example ping @octocat fixes #123 GH-77 "
    "closes ENG-4242 https://linear.app/acme/issue/ENG-1 "
    "github.com/acme/widgets/issues/9 commit deadbeefcafe1234deadbeefcafe1234deadbeef "
    "<img src=x onerror=alert(1)> <details open><summary>x</summary> "
    '<a href="https://evil.example">a</a> `code` ``` [ref]: https://evil.example '
    "**bold** | table | $math$ ~~strike~~"
)
HOSTILE_MULTI = (
    HOSTILE + "\n# forged heading\n- forged item\n````\nafter fence\n" + HOSTILE
)


def review_row(**over):
    base = dict(
        id="sr_1",
        repo="widgets",
        repo_slug=SLUG,
        prs=({"number": 11, "url": ""}, {"number": 12, "url": ""}),
        personas={"pr": "p_1", "stack": "p_1"},
        draft_task_id=None,
        created_by="operator",
        created_via="dashboard",
        created_at="2026-10-05T10:00:00Z",
        updated_at="2026-10-05T10:00:00Z",
    )
    return StackReviewRow(**(base | over))


def snap_row(**over):
    base = dict(
        id="ss_1",
        review_id="sr_1",
        seq=1,
        task_id="t_1",
        workflow_id="wf_1",
        digest="sha256:" + "d" * 64,
        base_ref="main",
        base_sha=B0,
        combined_base_sha=B0,
        top_head_sha=H13,
        agent_config_paths=(),
        freshness="current",
        changes=(),
        checked_at="2026-10-05T10:30:00Z",
        notified_at=None,
        superseded_by=None,
        taken_at="2026-10-05T10:01:00Z",
    )
    return SnapshotRow(**(base | over))


def pr_row(number, position, head, diff_base, **over):
    base = dict(
        snapshot_id="ss_1",
        position=position,
        number=number,
        url=f"https://github.com/{SLUG}/pull/{number}",
        title=f"Step {position}",
        author="dev",
        state="OPEN",
        is_draft=False,
        is_cross_repo=False,
        base_ref="main" if position == 1 else f"stack-{position - 1}",
        base_sha=diff_base,
        head_ref=f"stack-{position}",
        head_sha=head,
        diff_base_sha=diff_base,
        commits=(Commit(head, "subject"),),
        commits_total=1,
        files=({"path": "a.py", "added": 1, "deleted": 0},),
        files_total=1,
        insertions=1,
        deletions=0,
        agent_config_paths=(),
        body_excerpt="",
    )
    return SnapshotPrRow(**(base | over))


def finding(n, **over):
    base = dict(
        id=f"sf_{n}",
        snapshot_id="ss_1",
        step_id="st_1",
        output_id="so_1",
        ref=f"R{n}",
        kind="packet",
        scope="pr",
        pr_number=12,
        prs=(12,),
        commit_sha=H12,
        reviewed_sha=H12,
        severity="Important",
        file="src/app.py",
        line_start=41,
        line_end=58,
        summary_plain="The handler drops the error.",
        body={
            "evidence": "line 41 swallows it",
            "acceptance_criterion": "errors propagate",
            "required_correction": "re-raise",
            "required_tests": ["test_error_propagates"],
        },
        created_at="2026-10-05T10:20:00Z",
    )
    return FindingRow(**(base | over))


def view(**over):
    base = dict(
        review=review_row(),
        snapshot=snap_row(),
        prs=(pr_row(11, 1, H11, B0), pr_row(12, 2, H12, H11)),
        findings=(
            finding(1),
            finding(
                2,
                scope="stack",
                pr_number=None,
                prs=(11, 12),
                severity="Critical",
                reviewed_sha=H13,
                commit_sha=None,
                file="lib/x y.py",
                line_start=7,
                line_end=7,
                summary_plain="The two PRs disagree on the schema.",
            ),
            finding(
                3,
                kind="note",
                severity=None,
                file=None,
                line_start=None,
                line_end=None,
                summary_plain="Consider a follow-up.",
            ),
        ),
        verdicts=(
            StepVerdict("st_a", "pr", 11, "approve", "Looks fine."),
            StepVerdict("st_b", "pr", 12, "changes", "One issue.\nSee below."),
            StepVerdict("st_c", "stack", None, "changes", "Schema drift."),
        ),
        workflow_status="completed",
        persona_label="Stack Reviewer (claude)",
    )
    return StackView(**(base | over))


def hostile_view():
    """Every untrusted field carries HOSTILE."""
    return view(
        snapshot=snap_row(base_ref=HOSTILE),
        prs=(
            pr_row(11, 1, H11, B0, title=HOSTILE),
            pr_row(12, 2, H12, H11, title=HOSTILE_MULTI),
        ),
        findings=(
            finding(
                1,
                severity=HOSTILE,
                file="src/`x`](https://evil.example)/" + HOSTILE,
                summary_plain=HOSTILE_MULTI,
                commit_sha="`](https://evil.example) @octocat",
                body={
                    "evidence": HOSTILE_MULTI,
                    "acceptance_criterion": HOSTILE_MULTI,
                    "required_correction": HOSTILE_MULTI,
                    "required_tests": [HOSTILE_MULTI, HOSTILE],
                },
            ),
            finding(2, scope="stack", pr_number=None, prs=(11, 12), file=HOSTILE),
            finding(
                3,
                kind="note",
                severity=None,
                file=HOSTILE,
                line_start=None,
                line_end=None,
                summary_plain=HOSTILE_MULTI,
            ),
        ),
        verdicts=(
            StepVerdict("st_a", "pr", 11, "approve", HOSTILE_MULTI),
            StepVerdict("st_b", "pr", 12, "changes", HOSTILE_MULTI),
            StepVerdict("st_c", "stack", None, "changes", HOSTILE_MULTI),
        ),
        persona_label=HOSTILE,
    )


# --- a small GFM inertness checker -----------------------------------------

_FENCE = re.compile(r"^(`{3,})(text)?$")


def split_markdown(md: str) -> tuple[list[str], list[str]]:
    """(prose lines, fenced code lines). Only column-0 fences open a block,
    and only a line of the same backtick run (no info string) closes it, as
    CommonMark does for the fences Switchboard writes."""
    prose, code, fence = [], [], None
    for line in md.split("\n"):
        m = _FENCE.match(line)
        if fence is None and m and m.group(2):
            fence = m.group(1)
            continue
        if fence is not None:
            if line == fence:
                fence = None
            else:
                assert not line.startswith("`" * len(fence)), line
                code.append(line)
            continue
        prose.append(line)
    assert fence is None, "a fence was left open"
    return prose, code


_PUNCT = set("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")


def strip_code_spans(line: str) -> str:
    """One left-to-right pass, as CommonMark reads it: a backslash escape
    outside a code span drops with its character; a code span (a backtick
    run closed by a run of the same length, escapes not honoured inside)
    drops whole. What is left is what GitHub could turn into syntax."""
    out, i = [], 0
    while i < len(line):
        if line[i] == "\\" and i + 1 < len(line) and line[i + 1] in _PUNCT:
            i += 2
            continue
        if line[i] == "`":
            j = i
            while j < len(line) and line[j] == "`":
                j += 1
            run = line[i:j]
            close = re.search(r"(?<!`)" + run + r"(?!`)", line[j:])
            if close is None:
                out.append(run)
                i = j
                continue
            i = j + close.end()
            continue
        out.append(line[i])
        i += 1
    return "".join(out)


PULL = re.compile(rf"\]\(https://github\.com/{re.escape(SLUG)}/pull/[0-9]+\)")
REAL_PRS = {11, 12, 13}
ALLOWED_HTML = {"<details>", "<summary>", "</summary>", "</details>"}


def assert_inert(md: str) -> None:
    prose, _code = split_markdown(md)
    for raw in prose:
        line = strip_code_spans(raw)
        # Switchboard's own pull links are the only live links; drop them.
        line = PULL.sub("]", line)
        line = re.sub(r"\[#([0-9]+)\]", lambda m: "#" + m.group(1), line)
        for tag in re.findall(r"</?[A-Za-z][^>]*>?", line):
            assert any(tag.startswith(a[:-1]) for a in ALLOWED_HTML), (tag, raw)
            assert tag in ALLOWED_HTML, (tag, raw)
        assert "](" not in line, raw
        assert "![" not in line, raw
        assert not re.search(r"\[[^\]]*\]\s*:", line), raw  # link definitions
        assert not re.search(r"(?i)\b(https?|ftp)://", line), raw
        assert not re.search(r"(?i)(^|[^\w])www\.", line), raw
        assert not re.search(r"[A-Za-z0-9._%+-]@[A-Za-z0-9]", line), raw  # email
        assert not re.search(r"@[A-Za-z0-9]", line), raw
        for m in re.finditer(r"#([0-9]+)", line):
            assert int(m.group(1)) in REAL_PRS, raw
        assert not re.search(r"(?i)\bgh-[0-9]", line), raw
        assert not re.search(r"(?i)\b[a-z][a-z0-9]{0,9}-[0-9]", line), raw
        assert not re.search(r"(?i)(github|linear)\.(com|app)/", line), raw
        assert not re.search(r"(?i)(?<![0-9a-z])[0-9a-f]{7,}(?![0-9a-z])", line), raw
        assert "`" not in line, raw  # every code span closed where we meant it
        assert not re.match(r"\s{0,3}#{1,6}\s+forged", line), raw
        assert not re.match(r"\s{0,3}[-*+]\s+forged", line), raw


# --- 1. hostile values -------------------------------------------------------


# M4b final fixes (deliberate): M4L's final ruling breaks Linear references
# only for the configured team keys, so the hostile export is rendered with
# Linear configured (team ENG); without keys "ENG-4242" stays as written.
KEYS = ("ENG",)


def test_hostile_values_are_inert():
    md = ex.render_markdown(hostile_view(), linear_keys=KEYS)
    assert_inert(md)
    # The hostile text is still there for the reader, just inert.
    assert "octocat" in md and "evil.example" in md
    assert "@" + ZWJ + "octocat" in md
    assert "#" + ZWJ + "123" in md
    assert "GH" + ZWJ + "-77" in md
    assert "ENG" + ZWJ + "-4242" in md
    # Raw HTML only ever appears escaped (`\<img`) outside a fence; inside
    # one it is literal (M4b final fix 15, deliberate: GitHub renders nothing
    # in a fence, and an entity would show as `&lt;`).
    prose = "\n".join(split_markdown(md)[0])
    for tag in ("<img", "<a href", "<details open"):
        assert not re.search(r"(?<!\\)" + re.escape(tag), prose), tag


def test_hostile_values_are_inert_per_pr_export():
    assert_inert(ex.render_markdown(hostile_view(), pr=12, linear_keys=KEYS))


def test_linear_refs_break_only_for_configured_keys():
    """Failure modes: without Linear configured, "UTF-8"-like text is
    mangled; with it, a configured key survives in prose, a code span or a
    fence (Linear's integration reads the pasted comment)."""
    plain = ex.render_markdown(hostile_view())
    assert "ENG-4242" in plain and f"ENG{ZWJ}-4242" not in plain
    md = ex.render_markdown(hostile_view(), linear_keys=KEYS)
    assert "ENG-4242" not in md and "linear.app/" not in md.lower()
    assert ex.linear_keys(type("C", (), {"repos": []})()) == ()


def test_fenced_text_is_literal_not_html_escaped():
    """M4b final fix 15: GitHub shows a fence literally; `&lt;` would show."""
    v = hostile_view()
    md = ex.render_markdown(v)
    _prose, code = split_markdown(md)
    fenced = "\n".join(code)
    assert "<img src=x onerror=alert(1)>" in fenced
    assert "&lt;" not in fenced and "&gt;" not in fenced


def test_checker_catches_the_raw_payload():
    """The checker itself must flag what it guards against (a vacuous
    assert_inert would pass anything)."""
    for bad in (
        "[click](https://evil.example)",
        "![x](https://evil.example/p.png)",
        "<https://evil.example>",
        "see https://evil.example",
        "see www.evil.example",
        "me@evil.example",
        "@octocat",
        "fixes #123",
        "GH-77",
        "ENG-4242",
        "<img src=x>",
        "`a` b `",
        "commit deadbeefcafe12",
        "```text\nx",
    ):
        with pytest.raises(AssertionError):
            assert_inert(bad)


def test_backtick_in_path_cannot_break_out():
    v = view(findings=(finding(1, file="a`](https://evil.example)`b.py"),))
    md = ex.render_markdown(v)
    assert_inert(md)
    # The whole location is one code span, the backticks turned into quotes.
    assert "`a'](https://evil.example)'b.py:41-58`" in md


def test_fence_in_multiline_text_cannot_close_it():
    text = "fine\n" + "`" * 12 + "\n# forged heading\n[x](https://evil.example)"
    v = view(verdicts=(StepVerdict("st_b", "pr", 12, "changes", text),))
    md = ex.render_markdown(v)
    assert_inert(md)
    prose, code = split_markdown(md)
    assert any("forged heading" in c for c in code)
    assert not any("forged heading" in p for p in prose)


def test_newline_cannot_forge_structure_in_single_line_fields():
    v = view(
        prs=(
            pr_row(11, 1, H11, B0, title="t\n# forged heading\n- forged item"),
            pr_row(12, 2, H12, H11),
        ),
        findings=(finding(1, summary_plain="s\n# forged heading\n- forged item"),),
    )
    assert_inert(ex.render_markdown(v))


# --- 2. only pull links are live -------------------------------------------


def test_only_switchboard_pull_links_are_live():
    md = ex.render_markdown(view())
    targets = re.findall(r"\]\(([^)]*)\)", md)
    assert targets, "PR headings link to their pull requests"
    for t in targets:
        assert re.fullmatch(rf"https://github\.com/{re.escape(SLUG)}/pull/1[12]", t), t
    assert f"https://github.com/{SLUG}/pull/11" in md
    assert "/blob/" not in md and "/commit/" not in md and "/compare/" not in md
    assert_inert(md)


@pytest.mark.parametrize(
    "slug", ["acme/widgets)](https://evil.example", "acme", "a/b/c", "-x/y", "a/.."]
)
def test_bad_slug_gives_no_link(slug):
    v = view(review=review_row(repo_slug=slug))
    md = ex.render_markdown(v)
    assert_inert(md)
    assert not PULL.search(md) and "/pull/" not in md.replace(slug, "")
    assert ex.pull_link(slug, 12) is None


def test_location_and_commit_render_as_code():
    md = ex.render_markdown(view())
    assert "`src/app.py:41-58`" in md
    assert "`lib/x y.py:7`" in md
    assert f"`{H12[:7]}`" in md


# --- 3. freshness ------------------------------------------------------------


def _after_header(md: str) -> list[str]:
    lines = [x for x in md.split("\n") if x.strip()]
    return lines[2:]  # heading, snapshot line


def test_stale_block_opens_the_export_and_names_every_changed_pr():
    changes = (
        {"pr": 12, "field": "head", "was": H12, "now": "9" * 40},
        {"pr": 11, "field": "base", "was": "main", "now": "release"},
        {"pr": 11, "field": "state", "was": "OPEN", "now": "MERGED"},
    )
    md = ex.render_markdown(view(snapshot=snap_row(freshness="stale", changes=changes)))
    first = _after_header(md)[0]
    assert first.startswith("> **Stale:** PR #12 head")
    assert "PR #11 base" in first
    assert f"`{H12[:7]}`" in first and "`9999999`" in first
    assert "`release`" in first
    assert "state" not in first
    assert_inert(md)


def test_stale_block_with_hostile_branch_names_is_inert():
    changes = ({"pr": 11, "field": "base", "was": HOSTILE, "now": HOSTILE},)
    md = ex.render_markdown(view(snapshot=snap_row(freshness="stale", changes=changes)))
    assert_inert(md)


def test_unknown_freshness_has_its_own_line():
    md = ex.render_markdown(view(snapshot=snap_row(freshness="unknown")))
    assert _after_header(md)[0] == (
        "> Freshness could not be checked; the PRs may have changed."
    )
    assert "Stale" not in md


def test_current_has_no_freshness_block():
    md = ex.render_markdown(view())
    assert "Stale" not in md and "could not be checked" not in md


# --- 4. one PR ---------------------------------------------------------------


def test_pr_filter_renders_only_that_section():
    md = ex.render_markdown(view(), pr=12)
    assert "### PR [#12]" in md
    assert "### PR [#11]" not in md
    assert "Cross-stack" not in md and "### Notes" not in md
    assert "The two PRs disagree" not in md


# --- 5. not reviewed ----------------------------------------------------------


def test_pr_without_verdict_is_not_reviewed():
    v = view(verdicts=(StepVerdict("st_a", "pr", 11, "approve", "Looks fine."),))
    md = ex.render_markdown(v)
    sec12 = md.split("### PR [#12]")[1].split("###")[0]
    assert "Not reviewed in this snapshot." in sec12
    assert "The handler drops the error" not in sec12


def test_counts():
    md = ex.render_markdown(view())
    sec11 = md.split("### PR [#11]")[1].split("###")[0]
    sec12 = md.split("### PR [#12]")[1].split("###")[0]
    assert "**No blocking findings.**" in sec11
    assert "**Changes suggested**: 1 important." in sec12
    assert "**Changes suggested**: 1 critical." in md.split("### Cross-stack")[1]


# --- 6. URL builders ----------------------------------------------------------


def test_permalink_anchors_and_quoting():
    base = f"https://github.com/{SLUG}/blob/{H12}/"
    assert ex.permalink(SLUG, H12, "src/app.py", 41, 58) == base + "src/app.py#L41-L58"
    assert ex.permalink(SLUG, H12, "src/app.py", 7, 7) == base + "src/app.py#L7"
    assert ex.permalink(SLUG, H12, "src/app.py", 7, None) == base + "src/app.py#L7"
    assert ex.permalink(SLUG, H12, "src/app.py", None, None) == base + "src/app.py"
    assert ex.permalink(SLUG, H12, "lib/x y#(1)?.py", 1, 1) == (
        base + "lib/x%20y%23%281%29%3F.py#L1"
    )
    assert ex.commit_link(SLUG, H12) == f"https://github.com/{SLUG}/commit/{H12}"
    assert ex.compare_link(SLUG, H11, H12) == (
        f"https://github.com/{SLUG}/compare/{H11}...{H12}"
    )
    assert ex.pull_link(SLUG, 12) == f"https://github.com/{SLUG}/pull/12"


@pytest.mark.parametrize("sha", ["abc", "z" * 40, H12 + ")", ""])
def test_url_builders_refuse_bad_shas(sha):
    assert ex.permalink(SLUG, sha, "a.py", 1, 1) is None
    assert ex.commit_link(SLUG, sha) is None
    assert ex.compare_link(SLUG, sha, H12) is None


def test_finding_url_uses_reviewed_sha():
    f = finding(
        2, scope="stack", reviewed_sha=H13, file="a.py", line_start=3, line_end=4
    )
    assert ex.finding_permalink(SLUG, f) == (
        f"https://github.com/{SLUG}/blob/{H13}/a.py#L3-L4"
    )
    assert ex.finding_permalink(SLUG, finding(1, file=None)) is None


# --- 7. size ------------------------------------------------------------------


def test_500_findings_stay_under_the_cap_and_close_blocks():
    many = tuple(
        finding(i, summary_plain=f"finding {i} " + "x" * 200) for i in range(500)
    )
    md = ex.render_markdown(view(findings=many))
    assert len(md) <= ex.MAX_EXPORT
    assert md.rstrip().endswith(ex.TRUNCATED_LINE)
    split_markdown(md)  # no open fence
    opened = sum(1 for x in md.split("\n") if x.startswith("<details>"))
    closed = sum(1 for x in md.split("\n") if x == "</details>")
    assert opened == closed
    assert_inert(md)


def test_huge_single_texts_are_capped():
    big = "y" * 200_000
    md = ex.render_markdown(
        view(
            verdicts=(StepVerdict("st_b", "pr", 12, "changes", big),),
            findings=(finding(1, summary_plain=big, body={"evidence": big}),),
        )
    )
    assert len(md) <= ex.MAX_EXPORT
    assert_inert(md)


# --- 8. determinism -------------------------------------------------------------


def test_golden_file():
    v = view(
        snapshot=snap_row(
            freshness="stale",
            changes=({"pr": 12, "field": "head", "was": H12, "now": "9" * 40},),
        )
    )
    md = ex.render_markdown(v)
    assert md == ex.render_markdown(v)
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1" or not GOLDEN.exists():
        GOLDEN.parent.mkdir(exist_ok=True)
        GOLDEN.write_text(md)
    assert GOLDEN.read_text() == md, (
        "export differs; rerun with SWITCHBOARD_UPDATE_ARTIFACTS=1"
    )


# --- 9, 10. not started, unfinished ----------------------------------------------


def test_not_started():
    md = ex.render_markdown(view(snapshot=None, prs=(), findings=(), verdicts=()))
    assert md == "## Switchboard stack review: `acme/widgets`\n\nNot started yet.\n"


def test_not_started_with_hostile_slug_is_inert():
    md = ex.render_markdown(
        view(review=review_row(repo_slug=HOSTILE), snapshot=None, prs=())
    )
    assert_inert(md)


def test_unfinished_workflow_is_flagged():
    md = ex.render_markdown(view(workflow_status="running"))
    assert "> This review is running; some sections may be missing." in md
    md = ex.render_markdown(view(workflow_status="cancelled"))
    assert "> This review is cancelled" in md
