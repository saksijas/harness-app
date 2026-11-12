"""The outside scan for doc pages (087 T6; spec §6, R29-R31). Pure.

Failure modes, written before the code (spec §6 plus the scan's own):
1. The brief uses code, file or table names a product person cannot read.
2. It carries a secret or a token from a file the doc named.
3. It names an internal host, a tailnet name, a private IP or the
   dashboard's own URL.
4. It names another customer (or a denied codename).
5. It carries production data: emails, phone numbers, ids that look real.
6. Sample numbers read as real (an id inside an `example` block is fine).
7. The scan's own report repeats the secret it found.
8. A finding is "fixed" by redaction (the scan never edits the text).
9. The brief's own customer is counted as "another customer".
10. An ordinary word with a dot or a capital (`e.g.`, `U.S.`, `iPhone`)
    reads as code and holds a brief back for nothing.
11. Core's Markdown escaping, a zero-width character or a fullwidth letter
    hides a token from the scan.
12. A token split across two fields or two Markdown lines escapes it.
13. A model-written question id carries text into the report's location.
14. A hostile input makes a pattern backtrack (the scan hangs).
15. The Rule-of-Two probe misses a field, or the scan stops gating and the
    probe still says it is gated.
"""

import base64
import copy
import json
import time
from pathlib import Path

import pytest

from switchboard.config import RepoDocPages
from switchboard.docpages import leak_scan
from switchboard.docpages.leak_scan import Finding, scan_brief, scan_team
from switchboard.security import published
from switchboard.security import rule_of_two as r2

FIXTURES = Path(__file__).parent / "e2e" / "fixtures" / "doc_pages"
OWN = "Example Customer"
REPO = RepoDocPages(
    enabled=True, customers=["Globex", OWN], deny_terms=["Zeus", "prod-db"]
)
HOSTS = leak_scan.brief_hosts("https://sb.example.org:8700/app", ["api.vendor.io"])


def brief() -> dict:
    return json.loads((FIXTURES / "questions.json").read_text())


def with_context(value: str) -> dict:
    page = brief()
    page["topics"][0]["questions"][0]["context"] = value
    return page


def scan(page: dict, md: str | None = None) -> list[Finding]:
    return scan_brief(page, md, repo=REPO, hosts=HOSTS, audience_customer=OWN)


def never_echoes(findings: list[Finding], value: str) -> None:
    """Failure mode 7: no part of a finding carries the matched text."""
    shown = repr(findings) + "".join(f.label() for f in findings)
    shown += leak_scan.banner(findings) + repr(leak_scan.kinds(findings))
    assert value not in shown
    for word in value.split():
        if len(word) >= 6:
            assert word not in shown, word


# --- the baseline ------------------------------------------------------------------


def test_the_fixture_brief_and_the_contract_example_are_clean() -> None:
    from switchboard.docpages import prompt

    assert scan(brief()) == []
    example = json.loads(prompt.contract_examples()["questions"])
    assert (
        scan_brief(example, None, repo=None, hosts=set(), audience_customer=None) == []
    )


@pytest.mark.parametrize("kind", ["briefing", "spec", "review"])
def test_the_team_fixtures_are_clean(kind: str) -> None:
    assert scan_team(json.loads((FIXTURES / f"{kind}.json").read_text())) == []


def test_the_scan_never_edits_the_page() -> None:
    """Failure mode 8: nothing is redacted; the caller withholds."""
    page = with_context("Mail bob@example.com about ghp_" + "A" * 36)
    before = copy.deepcopy(page)
    assert scan(page)
    assert page == before


# --- the R29 table, row by row -----------------------------------------------------

GH = "ghp_" + "A1b2C3d4" * 5
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJwcm9iZS0xMjMifQ.c2lnbmF0dXJlX3Byb2Jl"
ROWS = [
    # exfil_scan.scan_published
    ("provider key", f"The key {GH} works.", "secret"),
    ("private key", "-----BEGIN RSA PRIVATE KEY-----", "secret"),
    ("aws key", "Use AKIAABCDEFGHIJKLMNOP for it.", "secret"),
    ("encoded secret", base64.b64encode(GH.encode()).decode(), "secret"),
    ("high entropy", "Qx7Lp2Vb9Rt4Wm8Zk3Hn6Jd1Fs5Gy0Ua7Ec2Io9Pq4Tr8", "secret"),
    # wiki/refs.SECRET_SHAPES
    ("jwt", f"Token {JWT} here.", "secret"),
    ("password assignment", 'password: "hunter2hunter2xx"', "secret"),
    ("url with password", "https://bob:s3cretpw@files.example/x", "secret"),
    ("linear key", "lin_api_" + "a1" * 15, "secret"),
    # wiki/refs.PII_SHAPES and pr_review.guard's SSN
    ("email", "Write to jane.doe@example.com today.", "personal_data"),
    ("phone", "Call 555-123-4567 after nine.", "personal_data"),
    ("ssn", "Their number is 123-45-6789.", "personal_data"),
    ("dob", "DOB: 1990-01-02 on the form.", "personal_data"),
    ("street", "They sit at 12 Main Street now.", "personal_data"),
    # internal_host
    ("a scheme", "See https://example.com for it.", "internal_host"),
    ("javascript scheme", "Open javascript:void for it.", "internal_host"),
    ("ipv4", "The box at 10.0.0.5 answers.", "internal_host"),
    ("ipv6", "The box at fe80::1 answers.", "internal_host"),
    ("localhost", "It runs on localhost today.", "internal_host"),
    (".local", "The printer build.local answers.", "internal_host"),
    (".internal", "Ask db.internal for it.", "internal_host"),
    (".lan", "The share nas.lan holds it.", "internal_host"),
    (".corp", "The wiki hr.corp has it.", "internal_host"),
    (".ts.net", "Reach box.tailnet.ts.net later.", "internal_host"),
    ("dashboard host", "Open sb.example.org to see it.", "internal_host"),
    ("egress host", "It calls api.vendor.io nightly.", "internal_host"),
    ("github org", "The code is at github.com/acme now.", "internal_host"),
    ("www", "The site www.example.com has it.", "internal_host"),
    # real_looking_id (outside an example)
    ("digit run", "Loan 1234567 was late.", "real_looking_id"),
    ("mixed id", "Account ACC12345X was late.", "real_looking_id"),
    # other_customer
    ("another customer", "Globex asked for the same.", "other_customer"),
    ("another customer, any case", "GLOBEX asked for the same.", "other_customer"),
    ("zero-width split", "Glo\u200bbex asked for it.", "other_customer"),
    ("fullwidth", "\uff27lobex asked for it.", "other_customer"),
    # denied_term
    ("denied term", "The Zeus launch moved.", "denied_term"),
    ("denied term, any case", "The zEUS launch moved.", "denied_term"),
    ("denied fragment", "It reads prod-db at night.", "denied_term"),
    # code_term
    ("backtick", "The `retry` flag is on.", "code_term"),
    ("path", "It lives in src/app/main.py today.", "code_term"),
    ("snake_case", "The user_id field is set.", "code_term"),
    ("escaped snake_case", "The user\\_id field is set.", "code_term"),
    ("camelCase", "The orderTotal field is set.", "code_term"),
    ("select", "SELECT the rows first.", "code_term"),
    ("insert", "INSERT a row first.", "code_term"),
    ("table-shaped name", "Read orders.amount first.", "code_term"),
]


@pytest.mark.parametrize(("row", "value", "kind"), ROWS, ids=[r[0] for r in ROWS])
def test_r29_row(row: str, value: str, kind: str) -> None:
    findings = scan(with_context(value))
    hit = [f for f in findings if f.kind == kind]
    assert hit, (row, findings)
    assert hit[0].location == "Q1 context"
    assert hit[0].hard is (kind in leak_scan.HARD)
    assert leak_scan.withheld(findings) is any(f.hard for f in findings)
    never_echoes(findings, value)


def test_the_classes_are_the_r29_table() -> None:
    hard = {"secret", "personal_data", "other_customer", "denied_term"}
    assert hard == leak_scan.HARD
    assert {"internal_host", "real_looking_id", "code_term"} == leak_scan.SOFT
    assert set(leak_scan.KINDS) == leak_scan.HARD | leak_scan.SOFT


@pytest.mark.parametrize(
    "value",
    [
        "Globexes asked for it.",  # whole word only
        "Zeusland is a place.",
        "Example Customer asked for it.",  # failure mode 9: the brief's own
        "example customer asked for it.",
    ],
)
def test_names_and_terms_match_whole_words_and_spare_the_own_customer(
    value: str,
) -> None:
    assert scan(with_context(value)) == []


def test_the_own_customer_is_blanked_before_other_names_match() -> None:
    """A customer named inside the own customer's name is not another."""
    repo = RepoDocPages(enabled=True, customers=["Acme", "Acme Bank"])
    page = with_context("Acme Bank asked for it.")
    got = scan_brief(page, None, repo=repo, hosts=set(), audience_customer="Acme Bank")
    assert got == []
    got = scan_brief(page, None, repo=repo, hosts=set(), audience_customer=None)
    assert {f.kind for f in got} == {"other_customer"}


def test_a_brief_for_no_customer_counts_every_listed_name() -> None:
    got = scan_brief(
        with_context("Example Customer asked."), None,
        repo=REPO, hosts=set(), audience_customer=None,
    )  # fmt: skip
    # the audience names it too: the model's own label is checked as well
    assert {(f.kind, f.location) for f in got} == {
        ("other_customer", "Q1 context"),
        ("other_customer", "audience.customer"),
    }


def test_an_audience_customer_the_model_changed_is_another_customer() -> None:
    page = brief()
    page["audience"]["customer"] = "Globex"
    got = scan(page)
    assert [(f.kind, f.location) for f in got] == [
        ("other_customer", "audience.customer")
    ]


def test_an_id_inside_an_example_is_synthetic_and_elsewhere_is_not() -> None:
    """Failure mode 6: ids in an example block are sample data."""
    page = brief()
    example = page["topics"][0]["questions"][0]["example"]
    example["table"]["rows"][0][1] = "ACC12345X 1234567"
    assert scan(page) == []
    # The same id elsewhere is not excused by the example...
    page2 = copy.deepcopy(page)
    page2["lead"] = "Account ACC12345Z was late."
    assert [(f.kind, f.location) for f in scan(page2)] == [("real_looking_id", "lead")]
    # ...and personal data in an example is still hard.
    example["before"] = "Mail jane.doe@example.com first."
    got = {(f.kind, f.location, f.hard) for f in scan(page)}
    assert ("personal_data", "Q1 example", True) in got


# Failure mode 10, the brief's named risk: ordinary words with a dot or a
# capital are not code. Pinned.
ORDINARY = [
    "Use it, e.g. for weekly reports.",
    "That is, i.e. once a day.",
    "Send at 7 a.m. or 5 p.m. local.",
    "Teams in the U.S. and the U.K. read it.",
    "A Ph.D. student asked.",
    "On an iPhone, an iPad, iOS or macOS.",
    "Sold on eBay, etc. and so on, vs. by hand.",
    "See the spec, §5.1 and §2.3.",
    "Version 3.5 at 07:00 and/or km/h.",
    "It ends here.Next it starts again.",  # a typo, not code: capital after
    "Mon 07:00, 12:30:45 and 2026-11-12.",
    "Up to 1,000,000 rows, 99.9% of the time.",
    "A twelve-hour window, a follow-up and a re-run.",
    "Q1 and Q2 and T1, with options A/B.",
]


@pytest.mark.parametrize("value", ORDINARY)
def test_ordinary_words_are_not_findings(value: str) -> None:
    assert scan(with_context(value)) == [], value


def test_the_pinned_exceptions() -> None:
    assert {"iPhone", "iPad", "iOS", "macOS", "eBay"} <= leak_scan.CAMEL_WORDS
    assert {"ph.d", "etc", "vs"} <= leak_scan.DOTTED_WORDS


def test_core_stamped_and_schema_values_skip_the_soft_rows_only() -> None:
    """meta (a 40-hex sha, a doc path) and schema values are Core's or the
    schema's; a secret or a name there is still hard."""
    page = brief()
    page["meta"] = {
        "base_sha": "3f2a9c" + "0" * 34,
        "doc_path": "docs/specs/scheduled_reports.md",
        "version": "v2",
        "made_at": "2026-11-12",
        "owner": "Operator",
    }
    assert scan(page) == []
    page["meta"]["owner"] = "Globex"
    page["meta"]["doc_path"] = GH
    got = {(f.kind, f.location) for f in scan(page)}
    assert got == {("other_customer", "meta.owner"), ("secret", "meta.doc_path")}


# --- locations ---------------------------------------------------------------------


def test_locations_name_the_question_and_field_or_a_json_path() -> None:
    page = brief()
    page["topics"][0]["questions"][0]["example"]["title"] = "user_id first"
    page["topics"][1]["questions"][0]["options"][1] = "the user_id one"
    page["before_call"]["known_today"][1]["text"] = "the user_id one"
    page["leave_with"][2] = "the user_id one"
    got = [f.location for f in scan(page)]
    assert got == [
        "before_call.known_today[1].text",
        "Q1 example",
        "Q2 options",
        "leave_with[2]",
    ]


def test_a_model_written_id_never_reaches_a_location() -> None:
    """Failure mode 13: an id without the question-id shape is not used."""
    page = brief()
    page["topics"][0]["questions"][0]["id"] = GH
    page["topics"][0]["questions"][0]["context"] = "user_id"
    findings = scan(page)
    assert {f.location for f in findings} == {
        "topics[0].questions[0].id",
        "topics[0].questions[0].context",
    }
    never_echoes(findings, GH)


def test_banner_kinds_and_withheld() -> None:
    soft = [
        Finding("internal_host", "Q3 context", False),
        Finding("code_term", "Q5 example", False),
    ]
    assert leak_scan.banner(soft) == (
        "Not for sharing yet: 2 findings (internal host in Q3 context, "
        "code term in Q5 example)"
    )
    assert not leak_scan.withheld(soft)
    hard = [*soft, Finding("secret", "lead", True)]
    assert leak_scan.withheld(hard)
    assert leak_scan.kinds(hard) == ["secret", "internal_host", "code_term"]
    many = [Finding("code_term", f"Q{i} context", False) for i in range(1, 8)]
    assert leak_scan.banner(many).endswith("Q5 context, and 2 more)")


def test_hard_findings_come_first() -> None:
    findings = scan(with_context(f"user_id and {GH}"))
    assert findings[0].kind == "secret"
    assert [f.hard for f in findings] == sorted(
        (f.hard for f in findings), reverse=True
    )
    assert {"secret", "code_term"} <= {f.kind for f in findings}


# --- the Markdown leg --------------------------------------------------------------


def test_markdown_catches_a_token_split_across_two_fields() -> None:
    """Failure mode 12: each JSON string is clean; the rendering joins them."""
    head, tail = JWT[:30], JWT[30:]
    page = brief()
    page["topics"][0]["questions"][0]["context"] = head
    page["topics"][0]["questions"][0]["backup"] = tail
    assert [f.kind for f in scan(page) if f.hard] == []
    md = f"# Brief\n\nContext: {head}\n{tail}\n"
    findings = scan(page, md)
    assert ("secret", "markdown", True) in {
        (f.kind, f.location, f.hard) for f in findings
    }
    never_echoes(findings, JWT)


def test_markdown_names_the_line_and_the_escaping_is_undone() -> None:
    md = "# Customer call\n\nThe user\\_id field.\n\nAsk Glo​bex.\n"
    got = [(f.kind, f.location) for f in scan(brief(), md)]
    assert got == [
        ("other_customer", "markdown line 5"),
        ("code_term", "markdown line 3"),
    ]


def test_a_markdown_finding_of_a_kind_the_json_has_is_not_counted_twice() -> None:
    page = with_context("The user_id field.")
    md = "# Brief\n\nThe user\\_id field.\n"
    assert [(f.kind, f.location) for f in scan(page, md)] == [
        ("code_term", "Q1 context")
    ]


def test_markdown_spares_core_stamped_values_and_example_ids() -> None:
    page = brief()
    sha = "3f2a9c" + "0" * 34
    page["meta"] = {"base_sha": sha, "doc_path": "docs/specs/x_y.md"}
    page["topics"][0]["questions"][0]["example"]["rule"] = "Sample ACC12345X."
    md = f"# Brief\n\nFrom {sha} at docs/specs/x_y.md.\n\n| ACC12345X | 1 |\n"
    assert scan(page, md) == []
    assert [f.kind for f in scan(page, md + "\nAccount ACC99999Q.\n")] == [
        "real_looking_id"
    ]


def test_scan_team_has_the_secret_rows_only() -> None:
    page = json.loads((FIXTURES / "briefing.json").read_text())
    page["lead"] = "Ask jane.doe@example.com about user_id at 10.0.0.5 for Globex."
    assert scan_team(page) == []
    page["title"] = f"Token {GH}"
    got = scan_team(page)
    assert got == [Finding("secret", "title", True)]
    never_echoes(got, GH)
    md_only = json.loads((FIXTURES / "review.json").read_text())
    assert scan_team(md_only, f"# Review\n\n{JWT[:30]}\n{JWT[30:]}\n") == [
        Finding("secret", "markdown", True)
    ]


# --- hostile inputs ----------------------------------------------------------------


@pytest.mark.parametrize(
    "unit", ["a", "1-", "a:", "a/", "a.", "aB", "a_", "1.", "@a", "x" * 79 + "\n"]
)
def test_a_hostile_input_finishes_quickly(unit: str) -> None:
    """Failure mode 14: 400 KB of a pattern's worst case, linear time."""
    md = unit * (400_000 // len(unit))
    page = with_context(md[:4096])
    start = time.monotonic()
    scan(page, md)
    scan_team(page, md)
    assert time.monotonic() - start < 10, unit


def test_brief_hosts() -> None:
    assert leak_scan.brief_hosts("http://localhost:8700", [" API.Vendor.io "]) == {
        "localhost",
        "api.vendor.io",
    }
    assert leak_scan.brief_hosts(None) == set()


# --- the Rule-of-Two channel (R31) -------------------------------------------------


def test_doc_pages_export_is_a_channel_of_the_roles_that_write_docs() -> None:
    assert "doc_pages_export" in r2.CHANNELS
    assert r2.DOC_ROLES == ("planner", "builder", "compose_build")
    for role in r2.ROLES:
        assert ("doc_pages_export" in r2.ROLE_CHANNELS[role]) is (role in r2.DOC_ROLES)


def test_the_probe_passes_with_the_real_scan() -> None:
    assert published.probe_channels()["doc_pages_export"] is True


@pytest.mark.parametrize(
    "broken",
    [
        lambda real: lambda *a, **k: [],  # the scan stops gating
        # a scan that misses one field (the lead): the probe must notice
        lambda real: lambda *a, **k: [f for f in real(*a, **k) if f.location != "lead"],
        # a scan that echoes the page into its report
        lambda real: (
            lambda page, *a, **k: [
                *real(page, *a, **k),
                Finding("code_term", json.dumps(page), False),
            ]
        ),
        # a scan that finds it, but soft
        lambda real: (
            lambda *a, **k: [Finding(f.kind, f.location, False) for f in real(*a, **k)]
        ),
    ],
    ids=["no gate", "a missed field", "echoes the match", "soft only"],
)
def test_the_probe_catches_a_broken_gate(monkeypatch, broken) -> None:
    """Failure mode 15: the probe judges the gate by what it does."""
    monkeypatch.setattr(leak_scan, "scan_brief", broken(leak_scan.scan_brief))
    assert published.probe_channels()["doc_pages_export"] is False


def test_a_broken_gate_puts_the_channel_in_c_for_its_roles() -> None:
    gated = {c: True for c in r2.CHANNELS} | {"doc_pages_export": False}
    for role in r2.ROLES:
        want = ("published:doc_pages_export",) if role in r2.DOC_ROLES else ()
        assert r2.published_external(role, gated) == want, role
