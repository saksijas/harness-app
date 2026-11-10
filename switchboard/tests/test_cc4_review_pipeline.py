"""CC4 in isolation: the pure triage table, the post-filter, the drafts and
the verdict tool's new keys (spec 2026-11-10-cc4 D2, D4, D5, D6).

Ways they can fail, written before the code:
1. a path lands in no bucket, or in a bucket its pattern does not name;
2. the items repeat, come in a changing order, or miss the always-on ones;
3. the filter keeps a finding below 0.5, drops one at exactly 0.5 or one
   with no confidence, or caps a proven Critical;
4. a defect in `checked` drafted twice in one round, or not at all;
5. a malformed `checked` entry or confidence is accepted by the tool;
6. `plain` is dropped instead of leading the finding's text."""

import pytest

from switchboard.compose import review_pipeline as rp
from switchboard.runtimes import worker_tools


def test_triage_buckets_and_items():
    got = rp.triage(["app/migrations/0001.sql", "README.md", "src/x/core/store.py"])
    assert got["buckets"] == ["schema", "state", "docs"]
    assert got["items"] == [
        "migration", "tx", "identity", "one-check", "cache", "docs", "tests",
        "skipped",
    ]  # fmt: skip
    assert rp.triage([]) == {"buckets": [], "items": ["tests", "skipped"]}
    assert rp.triage(["web-ui/src/App.tsx"])["buckets"] == ["ui"]
    assert rp.triage(["src/security/egress.py"])["buckets"] == ["security"]
    assert rp.triage(["src/switchboard/review_cli.py"])["buckets"] == ["interface"]
    assert rp.triage(["config.example/repos.yaml"])["buckets"] == ["config"]
    assert rp.triage(["src/x/helpers.py"])["buckets"] == ["code"]
    assert set(rp.ITEMS) >= {i for b in rp.BUCKETS for i in b[2]}


def test_postfilter():
    fs = [
        {"severity": "Critical", "text": "a", "confidence": 0.9, "proven": False},
        {"severity": "Critical", "text": "b", "confidence": 0.5, "proven": True},
        {"severity": "Important", "text": "c", "confidence": 0.49},
        {"severity": "Minor", "text": "d"},
    ]
    out = rp.postfilter(fs)
    assert [(f["text"], f["severity"]) for f in out.kept] == [
        ("a", "Important"), ("b", "Critical"), ("d", "Minor"),
    ]  # fmt: skip
    assert [f["text"] for f in out.dropped] == ["c"]
    assert (out.capped, out.unscored) == (1, 1)


def test_drafts_from_checked_defects_once_per_round():
    entry = {"item": "tx", "status": "checked", "method": "m", "result": "two txs",
             "defect": True, "severity": None, "path": None, "line": None}  # fmt: skip
    got = rp.drafts([], [entry], already=set())
    assert got == [{"severity": "Important", "path": None, "line": None,
                    "text": "tx: two txs"}]  # fmt: skip
    assert rp.drafts([], [entry], already={"tx"}) == []


def _body(**args):
    return worker_tools.pair_body("verdict", "reviewer", {"kind": "changes", **args})


def test_tool_keys():
    body = _body(
        findings=[{"severity": "Minor", "text": "tech", "plain": "plain words",
                   "confidence": 0.7, "proven": True}],
        checked=[{"item": "tx", "status": "not_reached", "reason": "no time"}],
    )  # fmt: skip
    (f,) = body["findings"]
    assert f["text"] == "plain words — details: tech"
    assert (f["confidence"], f["proven"]) == (0.7, True)
    assert body["checked"][0]["status"] == "not_reached"
    # a body without the new keys is unchanged
    assert _body(findings=[{"severity": "Minor", "text": "t"}])["findings"] == [
        {"severity": "Minor", "text": "t", "path": None, "line": None}
    ]


@pytest.mark.parametrize(
    "args",
    [
        {"checked": [{"item": "tx", "status": "checked"}]},  # no method/result
        {"checked": [{"item": "tx", "status": "not_reached"}]},  # no reason
        {"checked": [{"item": "tx", "status": "maybe", "reason": "r"}]},
        {"checked": [{"status": "not_reached", "reason": "r"}]},
        {"checked": "tx"},
        {"checked": [{"item": "tx", "status": "not_reached", "reason": "r", "x": 1}]},
        {"findings": [{"severity": "Minor", "text": "t", "confidence": 1.5}]},
        {"findings": [{"severity": "Minor", "text": "t", "confidence": True}]},
        {"findings": [{"severity": "Minor", "text": "t", "proven": "yes"}]},
    ],
)
def test_tool_refuses_bad_shapes(args):
    with pytest.raises(ValueError):
        _body(**args)
