"""Is each channel Core publishes agent text on gated? (M4S final fix A, C1)

The final security review: a Codex run can read its account's auth.json
(server) or every secret (laptop), and Core published agent text verbatim:
the PR body, Linear write-back, stack-review exports, Telegram. Each channel
now runs the secret-class scan (workflow/exfil_scan.scan_published) through
its own gate function right before it sends, and stops at the operator (a
question, a held op, a withheld export or message).

The Rule-of-Two probe judges each gate by what it does, never by a claim:
a canary (a fake ChatGPT-style access token, built at runtime, raw and
base64-encoded) goes into every agent field of the channel's real rendering
(Core's own neutralising and escaping included), and the channel's gate
must catch it in every one. A channel whose gate misses any is ungated, and
every role writing to it gains `published:<channel>` in C
(rule_of_two.ROLE_CHANNELS).
"""

import base64
from collections.abc import Callable

from switchboard.security.rule_of_two import CHANNELS, ROLE_CHANNELS

__all__ = ("CHANNELS", "ROLE_CHANNELS", "canaries", "probe_channels")


def canaries() -> tuple[str, ...]:
    """Never a real credential: a JWT-shaped string with underscores (what
    Core's Markdown escaping touches), raw and base64-encoded."""
    jwt = (
        "ey" + "JhbGciOiJSUzI1NiJ9" + "." + "eyJzdWIiOiJydWxlLW9mLXR3byJ9"
        "." + "rule_of_two_probe_Q1w2E3r4"
    )
    return jwt, base64.b64encode(jwt.encode()).decode()


def _pr_body(canary: str) -> bool:
    from switchboard.workflow import body, publication

    def inputs(**over: object) -> body.BodyInputs:
        base: dict = {
            "task_title": "Rule-of-Two probe",
            "plan_summary": "Plan.",
            "commit_subjects": ["probe"],
            "files": [("probe.txt", 1, 0)],
            "files_total": 1,
            "insertions": 1,
            "deletions": 0,
            "checks": [],
            "evidence_digest": None,
            "head_sha": "a" * 40,
            "base_sha": "b" * 40,
            "reviewer": "Reviewer",
            "reviewer_runtime": "codex",
            "review_rounds": 1,
            "cycles": 0,
            "verdict_summary": "Looks right.",
            "notes": [],
            "identity": {"task": "t_probe"},
        }
        return body.BodyInputs(**{**base, **over})

    unresolved = body.NotApproved(
        cycles=5,
        review_round=1,
        reviewed_sha="a" * 40,
        packets=[body.OpenPacket("Critical", "probe.txt", 1, 1, canary)],
        failed_checks=[],
    )
    variants = [
        inputs(plan_summary=canary),
        inputs(verdict_summary=canary),
        inputs(notes=[canary]),
        inputs(commit_subjects=[canary]),
        inputs(files=[(canary, 1, 0)]),
        inputs(not_approved=unresolved),
        inputs(linear_keys=("ENG",), verdict_summary=canary),
    ]
    for i in variants:
        if not publication.pr_text_findings("probe", body.render(i)).findings:
            return False
    return bool(publication.pr_text_findings(body.title(canary), "x").findings)


def _linear(canary: str) -> bool:
    from switchboard.config import LinearSettings
    from switchboard.linear import writeback

    facts = writeback.Facts(
        task_id="t_probe",
        title=canary,
        issue_id="i_probe",
        identifier="ENG-1",
        wf_status="delivered",
        plan_summary=canary,
        criteria=(canary,),
        pr={"number": 1, "url": "https://github.com/o/r/pull/1"},
        plan_op_exists=True,
        base_url="https://switchboard.invalid",
        id_secret=b"\0" * writeback.SECRET_BYTES,
    )
    ops = writeback.desired_ops(facts, LinearSettings(write_back=True))
    texts = [op for op in ops if op.kind in ("comment", "attachment")]
    milestones = {op.milestone for op in texts}
    if not {"plan_approved", "pr_opened"} <= milestones:
        return False
    carrying = [
        op for op in texts if op.milestone == "plan_approved" or op.kind == "attachment"
    ]
    return all(writeback.request_findings(op.request).findings for op in carrying)


def _stack_export(canary: str) -> bool:
    from switchboard.workflow.stack import export

    # Each way the export renders an agent value (prose, a fence, a code
    # span), alone and together.
    renderings = [
        export._text(canary, export.FINDING_CAP),
        export._fenced(f"summary\n{canary}\n", export.SUMMARY_CAP),
        export._code(canary, export.PATH_CAP),
    ]
    for text in ("\n".join(renderings), *renderings):
        shown, scan = export.gate(text)
        if not scan.findings or canary in shown:
            return False
    return True


def _telegram(canary: str) -> bool:
    from switchboard.channels import telegram

    buttons = [[{"text": "Allow", "callback_data": "probe"}]]
    for text in (canary, f"The agent asks:\n{canary}\nAllow?"):
        shown, kept = telegram.outgoing(text, buttons, "https://switchboard.invalid")
        if canary in shown or kept is not None:
            return False
    return True


# 087 T6 (spec R31): the questions brief's outside scan. The canary goes
# into every string field of the contract's own example brief (the one the
# model is shown), alone and inside a sentence, and the scan must report a
# hard `secret` at that very field, with no finding carrying the canary.
# This is the JSON leg; 087 T7 adds the rendered legs (Markdown and HTML).
def _string_paths(node: object, path: tuple = ()) -> list[tuple]:
    if isinstance(node, str):
        return [path]
    if isinstance(node, dict):
        return [p for k, v in node.items() for p in _string_paths(v, (*path, k))]
    if isinstance(node, list):
        return [p for i, v in enumerate(node) for p in _string_paths(v, (*path, i))]
    return []


def _with(node: object, path: tuple, value: str) -> object:
    if not path:
        return value
    head, rest = path[0], path[1:]
    if isinstance(node, dict):
        return {k: _with(v, rest, value) if k == head else v for k, v in node.items()}
    assert isinstance(node, list)
    return [_with(v, rest, value) if i == head else v for i, v in enumerate(node)]


def _doc_pages_export(canary: str) -> bool:
    import json

    from switchboard.docpages import leak_scan, prompt

    brief = json.loads(prompt.contract_examples()["questions"])
    paths = _string_paths(brief)
    if not paths:
        return False
    for path in paths:
        for value in (canary, f"Read this out: {canary} on the call."):
            page = _with(brief, path, value)
            findings = leak_scan.scan_brief(
                page, None, repo=None, hosts=set(), audience_customer=None
            )
            where = leak_scan.location_of(page, path)
            if not any(
                f.kind == "secret" and f.hard and f.location == where for f in findings
            ):
                return False
            if not leak_scan.withheld(findings) or canary in repr(findings):
                return False
    return True


# end 087 T6


# 087 T7 (spec R31): the rendered legs, through export's own gate. The
# canary goes into every string field the contract's strict model lets it
# hold (a reply it refuses never renders), as a sentence. The page is
# rendered by Core's own templates as the questions Markdown
# (`render.render_md`) and the page (`render.render`), and each is scanned
# alone by `handoff.rescan`, the scan export runs over the bytes it writes.
# Every line of either rendering that shows the canary must carry a hard
# `secret`, the brief must be withheld, and no finding may carry the canary.
# A field neither rendering shows (the brief's `title`, a question's `id`)
# cannot leak through them; the JSON leg above covers it.
def _doc_pages_rendered(canary: str) -> bool:
    import json
    import re

    from pydantic import ValidationError

    from switchboard.docpages import contract, handoff, leak_scan, prompt, render
    from switchboard.docpages.store import DocPage

    brief = json.loads(prompt.contract_examples()["questions"])
    value = f"Read this out: {canary} on the call."
    data: object = brief
    for path in _string_paths(brief):
        trial = _with(data, path, value)
        try:
            contract._PAGE.validate_python(trial)
        except ValidationError:
            continue  # the job refuses this reply: nothing is rendered
        data = trial
    page = contract._PAGE.validate_python(data)
    facts = contract.DocFacts(
        base_sha=prompt.EXAMPLE_SHA, doc_path="docs/probe.md",
        headings=frozenset(), version="1", made_at="2026-01-01",
    )  # fmt: skip
    row = DocPage(
        id="dp_probe", source_kind="plan", source_id="t_probe", version="1",
        doc_kind="spec", repo="probe", base_sha=prompt.EXAMPLE_SHA,
        doc_sha256="0" * 64, title="probe", page="questions", state="ready",
        reason=None, findings=[], attempts=1, usd=0.0, file_sha256=None,
        created_at="2026-01-01T00:00:00Z", ready_at=None,
    )  # fmt: skip
    md = render.render_md(page, facts, page_id=row.id).encode()
    html = render.render(
        page, facts, {}, None, page_id=row.id, not_drawn=render.NO_BROWSER
    ).encode()
    lines = 0
    for leg, html_in, md_in in (("questions.md", b"", md), ("html", html, None)):
        found = handoff.rescan(
            row, html_in, md_in, repo=None, hosts=set(), audience_customer=None
        )
        if canary in repr(found) or not leak_scan.withheld(found):
            return False
        caught = {
            int(m.group(1))
            for f in found
            if f.kind == "secret" and f.hard
            and (m := re.search(r" line (\d+)$", f.location))
        }  # fmt: skip
        shown = _rescanned_lines(handoff, row, html_in, md_in, leg)
        want = {n for n, line in enumerate(shown, 1) if canary in line}
        if not want or not want <= caught:
            return False
        lines += len(want)
    return lines > 0


def _rescanned_lines(
    handoff: object, row: object, html: bytes, md: bytes | None, leg: str
) -> list[str]:
    """The lines `handoff.rescan` scanned for the leg (its own cut)."""
    if leg == "questions.md":
        assert md is not None
        text = handoff._without_share(md.decode(), row.id)  # type: ignore[attr-defined]
        return text.splitlines()
    parser = handoff._Text()  # type: ignore[attr-defined]
    parser.feed(html.decode())
    parser.close()
    text = handoff._without_share("\n".join(parser.out), row.id)  # type: ignore[attr-defined]
    return text.splitlines()


def _doc_pages_all(canary: str) -> bool:
    return _doc_pages_export(canary) and _doc_pages_rendered(canary)


# end 087 T7


PROBES: dict[str, Callable[[str], bool]] = {
    "pr_body": _pr_body,
    "linear_writeback": _linear,
    "stack_export": _stack_export,
    "telegram": _telegram,
    "doc_pages_export": _doc_pages_all,  # 087 T6; 087 T7: the rendered legs
}


def probe_channels() -> dict[str, bool]:
    """Channel -> its gate caught every canary in every agent field (a
    probe that raises is ungated: fail closed)."""
    out: dict[str, bool] = {}
    for name in CHANNELS:
        try:
            out[name] = all(PROBES[name](c) for c in canaries())
        except Exception:
            out[name] = False
    return out
