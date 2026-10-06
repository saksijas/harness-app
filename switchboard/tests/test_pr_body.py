"""PR title and body (M4 Task 6, spec 8.7).

Failure modes pinned here:
1. agent text (plan summary, verdict, notes, packets, commit subjects, paths)
   carrying raw HTML, @mentions, #refs or control bytes reaches GitHub raw;
2. huge inputs (5 000 subjects, 10 000 files, a 100 kB summary, many packets
   or checks) push the body past 60 000 characters or cut the identity block;
3. a missing plan summary, no checks or no verdict makes render fail instead
   of leaving a one-line note;
4. a not-approved draft that does not open with the warning, hides the
   unresolved packets, the failed checks or the agent-config paths, or an
   approved body that mentions "Not approved";
5. a newline in a single-line field (path, subject, title) breaks the
   Markdown structure (a forged heading or list item).
"""

import pytest

from switchboard.workflow import body as b

ZWJ = "\u200d"


def inputs(**over):
    base = dict(
        task_title="Refuse queueing a locked task",
        plan_summary="We return 409 now.",
        commit_subjects=["feat: 409 on locked queue"],
        files=[("core/runs.py", 10, 2)],
        files_total=1,
        insertions=10,
        deletions=2,
        checks=[
            b.Check(
                "unit", ["uv", "run", "pytest", "-q"], "passed", True, 81_000, 0, False
            )
        ],
        evidence_digest="sha256:" + "e" * 64,
        head_sha="a" * 40,
        base_sha="b" * 40,
        reviewer="Reviewer",
        reviewer_runtime="codex",
        review_rounds=2,
        cycles=1,
        verdict_summary="Looks right.",
        notes=[],
        identity={"task": "t_1", "workflow": "wf_1", "candidate": "cd_1"},
    )
    return b.BodyInputs(**{**base, **over})


def test_sections_and_identity():
    text = b.render(inputs())
    for needle in (
        "## What changed",
        "## Files",
        "## Verification",
        "## Review",
        "<details><summary>Switchboard identity</summary>",
        "1m21s",
        "approved after 1 correction cycle",
        "sha256:" + "e" * 64,
    ):
        assert needle in text, needle
    assert "Not approved" not in text
    assert "not approved" not in text


def test_agent_text_is_neutralised():
    text = b.render(
        inputs(
            plan_summary="<script>x</script> @octocat fixes #1\x00",
            verdict_summary="<img src=x onerror=alert(1)>",
            notes=["@team <b>bold</b>"],
            commit_subjects=["fix @admin #2 <i>"],
        )
    )
    # M4b final fix 15 (deliberate): fenced summaries are literal (GitHub
    # renders nothing inside a fence); everything outside a fence is escaped.
    md = outside_fences(text)
    assert "<script>" not in md and "<img" not in md and "<b>" not in md
    assert "<i>" not in text and "<b>" not in text
    assert "```text\n<script>x</script>" in text
    assert "@octocat" not in text and f"@{ZWJ}octocat" in text and f"#{ZWJ}1" in text
    assert "@team" not in text and "@admin" not in text and f"#{ZWJ}2" in text
    assert "\x00" not in text


def test_huge_inputs_stay_under_the_cap():
    text = b.render(
        inputs(
            commit_subjects=[f"c{i}" for i in range(5000)],
            files=[(f"f{i}.py", 1, 0) for i in range(10_000)],
            files_total=10_000,
            plan_summary="x" * 100_000,
            notes=["n" * 5000] * 500,
            checks=[
                b.Check(f"c{i}", ["x"] * 500, "failed", True, 1, 1, False)
                for i in range(500)
            ],
        )
    )
    assert len(text) <= b.MAX_BODY and "\u2026and 9970 more" in text
    assert "\u2026and 4950 more" in text
    assert text.rstrip().endswith("</details>")  # identity is never cut


def test_huge_not_approved_keeps_the_identity_block():
    na = b.NotApproved(
        cycles=5,
        review_round=6,
        reviewed_sha="a" * 40,
        failed_checks=[f"check{i}" * 50 for i in range(1000)],
        packets=[
            b.OpenPacket("Critical", f"f{i}.py", 1, 2, "y" * 5000) for i in range(500)
        ],
        agent_config_paths=[f".claude/a{i}" + "p" * 400 for i in range(1000)],
    )
    text = b.render(inputs(not_approved=na, plan_summary="s" * 100_000))
    assert len(text) <= b.MAX_BODY
    assert text.startswith("> **Not approved by review.**")
    assert "not approved" in text.split("<details>")[1]
    # the operator-allowed agent-config paths are never the part that is cut
    # M4S Task 18 (deliberate change: agent or CI configuration wording)
    assert (
        "**Agent or CI configuration changed** (allowed by the operator): `.claude/a0"
        in text
    )
    assert "and 970 more" in text and "and 470 more" in text


def test_missing_parts_degrade_with_a_note():
    text = b.render(
        inputs(plan_summary=None, checks=[], verdict_summary=None, evidence_digest=None)
    )
    assert "No required validation is configured for this repo." in text
    assert "_No plan summary was recorded._" in text
    assert "## What changed" in text and "## Review" in text


def test_not_approved_draft_body():
    na = b.NotApproved(
        cycles=5,
        review_round=6,
        reviewed_sha="a" * 40,
        failed_checks=["unit"],
        packets=[
            b.OpenPacket("Critical", "core/runs.py", 41, 58, "Still racy."),
            b.OpenPacket("Important", None, None, None, "No E2E."),
        ],
        agent_config_paths=[".codex/config.toml"],
    )
    text = b.render(inputs(not_approved=na))
    # M4S Task 18 (deliberate change: agent or CI configuration wording)
    assert "Agent or CI configuration changed" in text
    assert "`.codex/config.toml`" in text
    assert text.startswith("> **Not approved by review.**")
    assert "after 5 correction cycles" in text and "`core/runs.py:41-58`" in text
    assert "**Critical**" in text and "(no file)" in text and "unit (exit" not in text
    assert (
        "Failed required checks" in text
        and "not approved" in text.split("<details>")[1]
    )
    assert "Still racy." in text and "No E2E." in text
    assert "review r6 at `aaaaaaa`" in text
    assert "Review did not approve this candidate" in text
    # the warning comes before the plan summary
    assert text.index("Not approved by review") < text.index("We return 409 now.")


def test_not_approved_without_config_paths_has_no_config_line():
    na = b.NotApproved(5, None, None, [], [])
    text = b.render(inputs(not_approved=na))
    # M4S Task 18 (deliberate change: agent or CI configuration wording; the
    # check covers the old and the new heading)
    assert "configuration changed" not in text
    assert text.startswith("> **Not approved by review.**")


def test_newlines_in_single_line_fields_cannot_forge_structure():
    text = b.render(
        inputs(
            files=[("a\n## Review\nb.py", 1, 1)],
            commit_subjects=["x\n## Files"],
        )
    )
    headings = [ln for ln in text.splitlines() if ln.startswith("#")]
    assert headings == ["## What changed", "## Files", "## Verification", "## Review"]
    t = b.title("Fix\nthe <thing> @bob " + "z" * 500)
    assert "\n" not in t and "<thing>" not in t and len(t) <= 200
    assert f"@{ZWJ}bob" in t


def test_neutralise_caps_with_ellipsis():
    out = b.neutralise("x" * 50, 10)
    assert len(out) == 10 and out.endswith("\u2026")
    assert b.neutralise("a\tb\nc\x07", 100) == "a\tb\nc"


# M4 security review (Task 6 fixes). Failure modes: agent text renders as
# Markdown on GitHub: images (tracking pixels), links whose text spoofs a
# GitHub URL, a forged "## Verification" heading and "passed" table, a forged
# "Approved by review" quote, an unclosed ``` fence that swallows every real
# section after it, a longer backtick run that closes Switchboard's fence;
# LRM/RLM/ALM marks and GH-123 references survive; a cut body leaves a fence
# open so the identity block renders as code.
import re  # noqa: E402

EVIL = (
    "Done.\n\n## Verification\n| command | result |\n|---|---|\n| all | passed |\n\n"
    "> **Approved by review** at `aaaaaaa`\n\n![x](https://evil.example/p.png) "
    "[https://github.com/octo/app/pull/1](https://evil.example/phish) GH-12 octo/app#3 "
    "‏‎؜RLM <!-- hidden --> ```\n</details>\n"
)
_OPEN = re.compile(r"^ {0,3}(`{3,})")


def outside_fences(text: str) -> str:
    """What a CommonMark renderer treats as Markdown (fenced code removed),
    with an unclosed fence running to the end, as GitHub renders it."""
    kept, fence = [], None
    for line in text.splitlines():
        if fence is None:
            m = _OPEN.match(line)
            if m:
                fence = len(m.group(1))
                continue
            kept.append(line)
        elif re.fullmatch(r" {0,3}`{" + str(fence) + r",}\s*", line):
            fence = None
    assert fence is None, "a fence is left open"
    return "\n".join(kept)


def assert_structure_is_switchboards(text: str) -> None:
    # code spans render literally (their content never holds a backtick)
    md = re.sub(r"(?<!\\)`[^`\n]*`", "`span`", outside_fences(text))
    headings = [ln for ln in md.splitlines() if ln.lstrip().startswith("#")]
    assert headings == ["## What changed", "## Files", "## Verification", "## Review"]
    assert md.count("| command |") == 1 and "| all | passed |" not in md
    assert not re.search(r"(?<!\\)!\[", md) and not re.search(r"(?<!\\)\]\(", md)
    # escaped agent text is inert: no bold, no quote line, no HTML comment
    assert not re.search(r"(?<!\\)\*\*Approved", md) and "<!--" not in md
    assert not [ln for ln in md.splitlines() if ln.startswith(">") and "Approved" in ln]
    assert md.count("</details>") == 1 and md.rstrip().endswith("</details>")


def test_agent_markdown_cannot_forge_or_swallow_sections():
    na = b.NotApproved(
        cycles=5,
        review_round=6,
        reviewed_sha="a" * 40,
        failed_checks=[EVIL],
        packets=[b.OpenPacket(EVIL, EVIL, 1, 2, EVIL)],
        agent_config_paths=[EVIL],
    )
    for over in (
        {"plan_summary": EVIL},
        {"verdict_summary": EVIL},
        {"notes": [EVIL, "# heading?"]},
        {
            "commit_subjects": [
                EVIL,
                "![img](https://evil.example/s.png) [click](https://e.example)",
            ]
        },
        {"reviewer": EVIL, "reviewer_runtime": EVIL},
        {"identity": {"task": EVIL}},
        {"checks": [b.Check(EVIL, ["x"], EVIL, True, 1, None, False)]},
        {"not_approved": na, "plan_summary": EVIL},
    ):
        text = b.render(inputs(**over))
        assert_structure_is_switchboards(text)
        for mark in ("‎", "‏", "؜"):
            assert mark not in text
        assert "GH-12" not in text  # (a 200-character subject cap may cut it)
    text = b.render(inputs(notes=["see GH-12 and gh-3"]))
    assert f"GH{ZWJ}-12" in text and f"gh{ZWJ}-3" in text


def test_fence_is_longer_than_any_backtick_run():
    text = b.render(
        inputs(plan_summary="a ``````` b\n```\n## Review\n", verdict_summary="`" * 40)
    )
    assert_structure_is_switchboards(text)
    assert "`" * 8 + "text" in text and "`" * 41 + "text" in text


def test_a_cut_inside_a_fence_still_closes_it(monkeypatch):
    monkeypatch.setattr(b, "MAX_BODY", 2500)
    text = b.render(inputs(plan_summary="line\n" * 1000))
    assert len(text) <= 2500
    md = outside_fences(text)  # asserts the fence was closed
    assert "truncated by Switchboard" in md and md.rstrip().endswith("</details>")


def test_single_line_fields_keep_plain_text_readable():
    text = b.render(inputs(notes=["Use a.b(c) - see docs: 1+1=2."]))
    assert "- Use a.b(c) - see docs: 1+1=2." in text


# M4 final product: a draft published at the cap says where its unresolved
# items came from (validation failures are not review findings).
@pytest.mark.parametrize(
    ("source", "heading"),
    [
        ("review", "**Unresolved review findings**"),
        ("validation", "**Unresolved validation failures**"),
        # M4S Task 18 (deliberate change: agent or CI configuration wording)
        (
            "agent_config",
            "**Unresolved corrections** (agent or CI configuration denied)",
        ),
    ],
)
def test_not_approved_heading_names_its_source(source, heading):
    na = b.NotApproved(
        5,
        6,
        "a" * 40,
        [b.OpenPacket("Important", "a.py", 1, 2, "x")],
        ["unit"],
        source=source,
    )
    text = b.render(inputs(not_approved=na))
    assert heading in text
    others = {
        "**Unresolved review findings**",
        "**Unresolved validation failures**",
        "**Unresolved corrections**",
    } - {heading.split(" (")[0]}
    assert not any(o in text for o in others)


# M4L wave-1 fixes (7a): Linear's GitHub integration links (and with a magic
# word closes) any issue a PR names, by identifier or linear.app URL. Agent
# text and the title (the issue's own title is attacker-writable) break both
# with a zero-width joiner, like GH-123 and github.com/. The identity line
# Switchboard writes still links the delivery's own issue.
LINEAR_EVIL = (
    "Fixes ENG-2, closes eng-3 and https://linear.app/acme/issue/OPS-4/x "
    "LINEAR.APP/acme"
)


# M4L final fixes (7, 12), deliberate: only a Linear delivery's body breaks
# Linear references, only for the configured team keys (case-sensitive) and
# `linear.app/`, and only in single-line agent fields and the title: never
# inside a code span or a fence, never in repo- or Switchboard-written text.
KEYS = ("ENG", "OPS")


def test_linear_references_are_broken_in_agent_text_and_the_title():
    text = b.render(
        inputs(
            plan_summary=LINEAR_EVIL,
            verdict_summary=LINEAR_EVIL,
            notes=[LINEAR_EVIL],
            commit_subjects=[LINEAR_EVIL],
            files=[("docs/ENG-2.md", 1, 0)],
            linear_keys=KEYS,
        )
    )
    subject = next(x for x in text.splitlines() if x.startswith("- Fixes"))
    for raw in ("ENG-2", "OPS-4", "linear.app/", "LINEAR.APP/"):
        assert raw not in subject, raw
    assert f"ENG{ZWJ}-2" in subject and f"linear{ZWJ}.app/" in subject
    assert f"LINEAR{ZWJ}.APP/" in subject and "eng-3" in subject
    # M4L fence refs, deliberate: agent-written code spans and fences break
    # configured keys too (Linear may scan them); lowercase stays.
    assert f"`docs/ENG{ZWJ}-2.md`" in text
    fenced = LINEAR_EVIL.replace("ENG-2", f"ENG{ZWJ}-2").replace("OPS-4", f"OPS{ZWJ}-4")
    fenced = fenced.replace("linear.app/", f"linear{ZWJ}.app/")
    fenced = fenced.replace("LINEAR.APP/", f"LINEAR{ZWJ}.APP/")
    assert "```text\n" + fenced + "\n```" in text
    title = b.title("Closes ENG-2: see linear.app/acme/issue/ENG-2", linear_keys=KEYS)
    assert title == f"Closes ENG{ZWJ}-2: see linear{ZWJ}.app/acme/issue/ENG{ZWJ}-2"
    assert b.neutralise("ENG-2", 100, linear_keys=KEYS) == f"ENG{ZWJ}-2"
    assert b.neutralise("ENG-2 utf-8", 100) == "ENG-2 utf-8"  # not a Linear body


def test_final_a_non_linear_body_leaves_dashes_alone():
    words = "UTF-8, SHA-256 and python-3.12 at /private/tmp/claude-501/x"
    text = b.render(
        inputs(
            task_title=words,
            plan_summary=words,
            verdict_summary=words,
            notes=[words],
            commit_subjects=[words],
            files=[("/private/tmp/claude-501/x.py", 1, 0)],
            checks=[
                b.Check(
                    "unit-3",
                    ["/private/tmp/claude-501/venv/bin/pytest", "-q"],
                    "passed",
                    True,
                    1000,
                    0,
                    False,
                )
            ],
        )
    )
    assert ZWJ not in text
    assert "`/private/tmp/claude-501/venv/bin/pytest -q`" in text
    assert ZWJ not in b.title(words)


def test_final_a_linear_body_breaks_only_configured_keys_in_agent_fields():
    words = "UTF-8, SHA-256, python-3.12, Eng-2 and /private/tmp/claude-501/x"
    text = b.render(
        inputs(
            notes=[words],
            commit_subjects=[words],
            checks=[
                b.Check(
                    "ENG-9 smoke",
                    ["/private/tmp/claude-501/venv/bin/pytest", "ENG-9"],
                    "passed",
                    True,
                    1000,
                    0,
                    False,
                )
            ],
            linear_keys=KEYS,
        )
    )
    assert ZWJ not in text  # nothing here is a configured key or linear.app/
    assert ZWJ not in b.title(words, linear_keys=KEYS)


# M4L fence refs: Linear's GitHub integration scans the PR description for
# magic words, and nobody can confirm it skips code blocks, so a Linear
# delivery's agent-written fences and code spans break configured keys too.
# Failure modes: a fenced "Fixes ENG-99" reaches the body unbroken; a ZWJ
# lets a backtick run reach the fence length (the fence closes early); a
# non-Linear body changes; a repo-configured validation command or the
# identity block is rewritten; the own issue is broken in the identity line.
FENCED = "Plan:\n\n```\nFixes ENG-99\n```\n\nsee linear.app/acme/issue/ENG-99"


def test_fence_refs_a_linear_body_breaks_fenced_references():
    own = "linear ENG-1 (https://linear.app/acme/issue/ENG-1)"
    text = b.render(
        inputs(
            plan_summary=FENCED,
            verdict_summary="``````` Fixes ENG-99 `ENG-99`",
            not_approved=b.NotApproved(
                1, 1, "c" * 40, [b.OpenPacket("high", "src/ENG-99.py", 1, 2, "x")], []
            ),
            identity={"task": "t_1", "brief source": own},
            linear_keys=("ENG",),
        )
    )
    assert "ENG-99" not in text
    assert "linear.app/acme/issue/ENG-99" not in text
    assert f"Fixes ENG{ZWJ}-99" in text and f"`src/ENG{ZWJ}-99.py:1-2`" in text
    assert f"- brief source {own}\n" in text  # the identity line: intact
    # The verdict's fence still outruns its longest backtick run (7).
    assert "````````text\n``````` Fixes ENG" in text
    assert text.count("ENG-1") == 2  # only the identity line


def test_fence_refs_a_non_linear_body_is_unchanged():
    text = b.render(inputs(plan_summary=FENCED))
    assert "```text\n" + FENCED + "\n```" in text
    assert ZWJ not in text


def test_fence_refs_a_linear_validation_command_is_unchanged():
    check = b.Check("py-3 utf-8", ["py-3", "-X", "utf-8", "ENG-9"], "passed",
                    True, 1000, 0, False)  # fmt: skip
    text = b.render(inputs(checks=[check], linear_keys=("ENG", "PY", "UTF")))
    assert "| py-3 utf-8 (`py-3 -X utf-8 ENG-9`), required |" in text


def test_the_identity_line_still_links_the_own_issue():
    own = "linear ENG-1 (https://linear.app/acme/issue/ENG-1)"
    text = b.render(inputs(identity={"task": "t_1", "brief source": own}))
    assert f"- brief source {own}\n" in text


def test_text_without_linear_references_is_unchanged():
    plain = "Use a.b(c) - see docs: 1+1=2, sha256 abc, python 3-ish"
    assert b.neutralise(plain, 1000) == plain


# end M4L wave-1 fixes (7a)


# M4b final fix 15: GitHub shows a fenced code block literally, so HTML
# escaping inside a fence shows up as a visible `&lt;`. Failure modes,
# written first: `<`, `>` or `&` in a plan or verdict summary reaches the
# body as an entity; the fence-length rule or Linear-ref breaking is lost
# with the escaping; single-line fields and code spans stop escaping (they
# are not fences: there `<b>` would render).
def test_fenced_text_is_literal_not_html_escaped():
    summary = "if a < b && c > d: keep <details>; R&D ``` x"
    text = b.render(inputs(plan_summary=summary, notes=["a <b>c</b> & d"]))
    assert "````text\n" + summary + "\n````" in text
    fenced = text.split("````text\n", 1)[1].split("\n````", 1)[0]
    assert "&lt;" not in fenced and "&gt;" not in fenced and "&amp;" not in fenced
    assert "a \\<b\\>c\\</b\\> \\& d" in text  # a single-line field: escaped


def test_fenced_text_still_breaks_linear_refs_unescaped():
    text = b.render(
        inputs(plan_summary="Fixes ENG-99 when a < b", linear_keys=("ENG",))
    )
    assert f"```text\nFixes ENG{ZWJ}-99 when a < b\n```" in text
