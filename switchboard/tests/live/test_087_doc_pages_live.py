"""087 T9: one real Diagrammer call per page kind, the check to run before
turning `doc_pages.enabled` on. Opt-in: `uv run pytest -m live
tests/live/test_087_doc_pages_live.py` with SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR
set to a logged-in Claude config dir; skipped without it.

Each call is the job's own: the seeded Diagrammer's instructions then Core's
contract (`prompt.build`), no tools, one turn (`model_call.ask_isolated`), the
reply read by `contract.read` with the job's one retry. A page passes when it
is a valid `switchboard.doc_page/1`, renders through Core's templates and the
sanitiser (`render.render`, figures shown as source: no browser here), and
the scan finds no hard finding. The questions brief takes the outside
questions the other three pages asked (R27). The rendered pages are written
to the test's tmp dir, and their paths printed, to look at.

Ways it can fail, written first:
1. the contract or its examples drifted from what the model writes, so every
   real page is `failed` (the retry does not fix it);
2. a real reply does not render, or the sanitiser refuses Core's own output;
3. the model writes a secret-shaped string or code terms into a brief;
4. no page asks an outside question, so a brief is never made (reported, not
   failed: the doc decides that).
"""

import json
import os
from pathlib import Path
from typing import Any

import pytest
import yaml

from switchboard.config import DocPagesSettings
from switchboard.core.model_call import ask_isolated
from switchboard.docpages import contract, leak_scan, prompt, render
from switchboard.docpages.job import OUTSIDE, _questions_in
from switchboard.runtimes.sandbox import isolation_options

pytestmark = pytest.mark.live

BASE_SHA = "3f2a9c1e5b7d4a6c8e0f1a2b3c4d5e6f7a8b9c0d"
DOC_PATH = "docs/specs/2026-11-12-saved-searches-design.md"
SPEC = """# Saved searches

## 1. The problem

People run the same search on the Reports page every morning. They retype the
filters each time, and a typo gives them the wrong report.

## 2. What we decided

- D1: a saved search keeps the filters, not the results (decided by the
  operator, 2026-11-10).
- D2: a person can keep at most 20 saved searches (decided by the spec author,
  2026-11-12; a default until product answers Q1).

## 3. How it works

1. On the Reports page, **Save search** asks for a name.
2. The saved search shows in a list under the search box.
3. Picking it fills the filters and runs the search.

## 4. Where the data lives

A new table `saved_searches` (owner, name, filters as JSON, created_at). The
filters are the same JSON the search box sends today.

## 5. Open questions

- Q1 (product): is 20 saved searches per person enough?
- Q2 (customer): do teams want to share a saved search with each other?

## 6. Out of scope

Scheduled searches and sending results by email.
"""
PAGE_ID = "dp_00000000live"
SIBLINGS = ("briefing", "spec", "review", "questions")


def diagrammer_instructions() -> str:
    seed = Path(__file__).resolve().parents[2] / "src/switchboard/personas_seed.yaml"
    rows = yaml.safe_load(seed.read_text("utf-8"))["personas"]
    row = next(r for r in rows if r.get("seed_key") == "diagrammer")
    return str(row.get("instructions") or "")


def facts(question_ids: frozenset[str] = frozenset()) -> contract.DocFacts:
    return contract.DocFacts(
        base_sha=BASE_SHA,
        doc_path=DOC_PATH,
        headings=contract.anchors_of(SPEC),
        version="20261112T120000Z",
        made_at="2026-11-12",
        question_ids=question_ids,
    )


async def make(
    kind: str, config_dir: Path, prior: list[dict[str, Any]], customer: str | None
) -> tuple[Any, contract.DocFacts]:
    s = DocPagesSettings()
    doc = facts(frozenset(str(q.get("id")) for q in prior))
    system, ask = prompt.build(
        kind, prompt.SourceDoc(doc, "spec", ((DOC_PATH, SPEC),)), (), prior,
        instructions=diagrammer_instructions(), customer=customer,
    )  # fmt: skip
    reasons: list[str] = []
    for n in (1, 2):
        body = ask if n == 1 else f"{ask}\n\n{prompt.retry_text(reasons)}"
        result = await ask_isolated(
            body, system=system, model=s.model, timeout_s=s.timeout_s,
            cli_path=None, isolation=isolation_options(config_dir, None),
            max_tokens=s.max_tokens,
        )  # fmt: skip
        page, reasons = contract.read(result.text, doc)
        print(f"{kind}: call {n}, ${result.usage_usd:.3f}, {len(reasons)} reasons")
        if page is not None:
            return contract.stamp(page, doc, owner="Operator"), doc
    pytest.fail(f"{kind}: refused twice: {reasons[:6]}")


@pytest.mark.skipif(
    not os.environ.get("SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR"),
    reason="needs SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR (a logged-in Claude config dir)",
)
async def test_one_real_page_per_kind(tmp_path: Path) -> None:
    config_dir = Path(os.environ["SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR"])
    outside: dict[str, dict[str, Any]] = {}
    for kind in ("briefing", "spec", "review"):
        page, doc = await make(kind, config_dir, [], None)
        html = render.render(
            page, doc, {}, None, page_id=PAGE_ID, siblings=SIBLINGS,
            not_drawn=render.NO_BROWSER,
        )  # fmt: skip
        hard = [f.label() for f in leak_scan.scan_team(page) if f.hard]
        assert not hard, f"{kind}: {hard}"
        (tmp_path / f"{kind}.html").write_text(html, "utf-8")
        for q in _questions_in(page.model_dump(by_alias=True)):
            if q["audience"].get("kind") in OUTSIDE:
                outside.setdefault(str(q.get("id")), q)
    if not outside:
        pytest.skip(f"no page asked an outside question; pages in {tmp_path}")
    prior = list(outside.values())
    customer = next(
        (str(q["audience"].get("label") or "") or None for q in prior
         if q["audience"].get("kind") == "customer"),
        None,
    )  # fmt: skip
    brief, doc = await make("questions", config_dir, prior, customer)
    md = render.render_md(brief, doc, page_id=PAGE_ID)
    found = leak_scan.scan_brief(
        brief, md, repo=None, hosts=leak_scan.brief_hosts(None),
        audience_customer=customer,
    )  # fmt: skip
    hard = [f.label() for f in found if f.hard]
    assert not hard, f"questions: {hard}"
    banner = leak_scan.banner(found) if found else None
    html = render.render(
        brief, doc, {}, banner, page_id=PAGE_ID, siblings=SIBLINGS,
        not_drawn=render.NO_BROWSER,
    )  # fmt: skip
    (tmp_path / "questions.html").write_text(html, "utf-8")
    (tmp_path / "questions.md").write_text(md, "utf-8")
    (tmp_path / "findings.json").write_text(
        json.dumps([f.label() for f in found], indent=1), "utf-8"
    )
    print(f"pages in {tmp_path}; soft findings in the brief: {len(found)}")
