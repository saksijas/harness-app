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
    for kind in leak_scan.KINDS:  # the kind names are Core's words
        shown = shown.replace(kind, "").replace(kind.replace("_", " "), "")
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


# The T6 security review's probes (probe1.py, probe2.py), one row each:
# (payload, the kinds that must be found, or () for a pinned gap or a clean
# row). Repo: customers Globex, Acme, Acme Bank, Initech Ltd; own Acme.
AWS = "AKIAIOSFODNN7EXAMPLQ"
REVIEW_REPO = RepoDocPages(
    enabled=True,
    customers=["Globex", "Acme", "Acme Bank", "Initech Ltd"],
    deny_terms=["Zeus", "prod-db"],
)
REVIEW_HOSTS = leak_scan.brief_hosts(
    "https://sb.tail1234.ts.net:8700/app", ["api.vendor.io"]
)
REVIEW = [
    # C2 confusables and mixed scripts
    (
        "cyrillic o in Globex",
        "We asked Gl\u043ebex about this.",
        {"other_customer", "mixed_script"},
    ),
    (
        "deny Zeus cyrillic e",
        "Project Z\u0435us ships.",
        {"denied_term", "mixed_script"},
    ),
    ("cyrillic i host", "db.\u0456nternal", {"internal_host", "mixed_script"}),
    (
        "cyrillic e email",
        "Write to jane.doe@\u0435xample.com please",
        {"personal_data"},
    ),
    # C1 default-ignorable code points
    ("soft hyphen Globex", "We asked Glo\u00adbex about this.", {"other_customer"}),
    ("LRM inside Globex", "We asked Glo\u200ebex about this.", {"other_customer"}),
    ("RLO inside Globex", "We asked Glo\u202ebex about this.", {"other_customer"}),
    ("invisible separator", "We asked Glo\u2063bex about this.", {"other_customer"}),
    ("CGJ", "We asked Glo\u034fbex about this.", {"other_customer"}),
    ("variation selector", "We asked Glo\ufe0fbex about this.", {"other_customer"}),
    ("tag character", "We asked Glo\U000e0062bex about this.", {"other_customer"}),
    ("ssn soft hyphen", "SSN 123\u00ad-45-6789", {"personal_data"}),
    ("aws key soft hyphen", "key AKIA\u00adIOSFODNN7EXAMPLQ", {"secret"}),
    ("aws key LRM", "key AKIA\u200eIOSFODNN7EXAMPLQ", {"secret"}),
    ("email soft hyphen", "Write to jane.d\u00adoe@example.com", {"personal_data"}),
    # names and terms: separators, case, digits, entities, encodings
    ("Globex_prod", "Our globex_prod tenant.", {"other_customer"}),
    ("Globex2024", "Our Globex2024 tenant.", {"other_customer"}),
    ("Acme Bank with own Acme", "Like Acme Bank did.", {"other_customer"}),
    ("Initech Ltd over a line", "Like INITECH\n Ltd did.", {"other_customer"}),
    ("Initech&nbsp;Ltd", "Like Initech&nbsp;Ltd did.", {"other_customer"}),
    ("Initech nbsp", "Like Initech\u00a0Ltd did.", {"other_customer"}),
    ("entity Globex", "We asked Glob&#101;x.", {"other_customer"}),
    ("url-encoded Globex", "We asked Glob%65x.", {"other_customer"}),
    ("deny prod db spaced", "the prod db host", {"denied_term"}),
    ("deny prod_db", "the prod_db host", {"denied_term"}),
    # secrets
    ("aws key", f"key {AWS}", {"secret"}),
    ("aws key spaced", "key AKIA IOSF ODNN 7EXA MPLQ", {"secret"}),
    ("aws key base64", "key " + base64.b64encode(AWS.encode()).decode(), {"secret"}),
    ("aws key hex", "key " + AWS.encode().hex(), {"secret"}),
    ("aws key url-encoded", "key %41KIAIOSFODNN7EX%41MPLQ", {"secret"}),
    (
        "jwt",
        "token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop",
        {"secret"},
    ),
    (
        "connection string",
        "Server=db01;User Id=sa;Password=hunter2hunter2;",
        {"secret"},
    ),
    ("pwd bare", "pwd: Tr0ub4dor&3x", {"secret"}),
    ("token bare", "token=abc123def456", {"secret"}),
    (
        "postgres url with password",
        "postgres://app:s3cretpw@db.internal:5432/app",
        {"secret"},
    ),
    ("postgres url", "postgres://db.internal:5432/app", {"internal_host"}),
    # personal data
    ("email", "Write to jane.doe@globexmail.com please", {"personal_data"}),
    ("email entity", "Write to jane.doe&#64;example.com please", {"personal_data"}),
    ("email %40", "Write to jane.doe%40example.com", {"personal_data"}),
    ("email fullwidth @", "Write to jane.doe\uff20example.com", {"personal_data"}),
    ("phone", "Call 415-555-0132 today", {"personal_data"}),
    ("phone international", "Call +44 20 7946 0958 today", {"personal_data"}),
    ("phone international dashes", "Call +1-415-555-0132 today", {"personal_data"}),
    ("ssn", "SSN 123-45-6789", {"personal_data"}),
    ("card spaced", "card 4111 1111 1111 1111", {"personal_data"}),
    ("card dashed", "card 5500-0000-0000-0004", {"personal_data"}),
    # hosts
    ("private ip", "host 10.0.0.5", {"internal_host"}),
    ("fullwidth ip", "host \uff11\uff10.0.0.5", {"internal_host"}),
    ("ideographic dots ip", "host 10\u30020\u30020\u30025", {"internal_host"}),
    ("db dot internal", "db dot internal", {"internal_host"}),
    ("dashboard tailnet host", "see sb.tail1234.ts.net", {"internal_host"}),
    ("egress host", "via api.vendor.io", {"internal_host"}),
    ("markdown link href", "[the docs](db.corp)", {"internal_host"}),
    ("markdown link text", "[db.corp](https://x)", {"internal_host"}),
    ("ipv6", "fd00::1 host", {"internal_host"}),
    ("localhost", "localhost", {"internal_host"}),
    # ids
    ("phone without separators", "Call 4155550132 today", {"real_looking_id"}),
    ("iban", "IBAN GB82WEST12345698765432", {"real_looking_id"}),
    ("hex ip", "0x0a000005", {"real_looking_id"}),
    ("decimal ip", "http2 167772165", {"real_looking_id"}),
    ("account id", "account 12345678", {"real_looking_id"}),
    ("mixed id", "loan LN2024AB99", {"real_looking_id"}),
    ("aws key reversed", "key " + AWS[::-1], {"real_looking_id"}),
    # Not covered (soft at most), pinned so a change is seen: spelled-out or
    # letter-spaced text reads as ordinary words. Follow-up in the report.
    ("letter-spaced name", "Like G l o b e x did.", set()),
    ("spelled phone", "Call four one five five five five zero one three two", set()),
    ("spelled account", "account one two three four five six seven eight", set()),
    ("email [at] [dot]", "Write to jane.doe [at] example [dot] com", {"code_term"}),
]


@pytest.mark.parametrize(("row", "value", "want"), REVIEW, ids=[r[0] for r in REVIEW])
def test_review_probe_row(row: str, value: str, want: set[str]) -> None:
    findings = scan_brief(
        with_context(value), None,
        repo=REVIEW_REPO, hosts=REVIEW_HOSTS, audience_customer="Acme",
    )  # fmt: skip
    got = {f.kind for f in findings}
    assert want <= got, (row, findings)
    if not want:
        assert not leak_scan.withheld(findings), (row, findings)
    for f in findings:
        assert f.location == "Q1 context", (row, f)
        assert f.hard is (f.kind in leak_scan.HARD)
    never_echoes(findings, value)


def test_review_rows_reach_scan_team_too() -> None:
    """C1: the team pages' secret rows read the same forms."""
    page = json.loads((FIXTURES / "briefing.json").read_text())
    for value in ("key AKIA\u00adIOSFODNN7EXAMPLQ", "key AKIA IOSF ODNN 7EXA MPLQ"):
        page["lead"] = value
        assert scan_team(page) == [Finding("secret", "lead", True)], value


def _q(page: dict) -> dict:
    return page["topics"][0]["questions"][0]


@pytest.mark.parametrize(
    ("row", "md", "want"),
    [
        ("aws split across list items", "## Q1\n\nOptions:\n\n- Key part AKIAIOSF\n"
         "- ODNN7EXAMPLQ rest\n", ("secret", "markdown")),
        ("aws split across table cells",
         "| a | b |\n|---|---|\n| AKIAIOSF | ODNN7EXAMPLQ |\n",
         ("secret", "markdown")),
        ("jwt over 3 list lines",
         "- eyJhbGciOiJIUzI1NiJ9.\n- eyJzdWIiOiIxMjM0NTY3ODkwIn0.\n"
         "- abcdefghijklmnop\n", ("secret", "markdown")),
        ("name split over lines", "Glo\nbex", ("other_customer", "markdown")),
        ("aws in a quote", "> key AKIAIOSFODNN7EXAMPLQ\n",
         ("secret", "markdown line 1")),
    ],
)  # fmt: skip
def test_review_markdown_row(row: str, md: str, want: tuple[str, str]) -> None:
    """I2: markup stripped, 2- and 3-line windows, chunks joined."""
    page = brief()
    _q(page)["options"] = ["Key part AKIAIOSF", "ODNN7EXAMPLQ rest"]
    findings = scan_brief(
        page, md, repo=REVIEW_REPO, hosts=set(), audience_customer="Acme"
    )
    assert want in {(f.kind, f.location) for f in findings}, (row, findings)
    assert leak_scan.withheld(findings)
    never_echoes(findings, "AKIAIOSFODNN7EXAMPLQ")


def test_a_markdown_only_secret_is_listed_beside_the_json_one() -> None:
    page = brief()
    _q(page)["context"] = f"key {AWS}"
    findings = scan(page, "fine\nghp_" + "a" * 36 + "\n")
    got = {(f.kind, f.location) for f in findings}
    assert {("secret", "Q1 context"), ("secret", "markdown line 2")} <= got


def test_an_unchecked_page_scans_its_keys_and_never_shows_them() -> None:
    """A raw dict's unknown key is text: scanned, and shown as `?`."""
    page = brief()
    _q(page)[AWS] = "x"
    page["Globex_secret_plan"] = {"note": "hi"}
    findings = scan(page)
    got = {(f.kind, f.location) for f in findings}
    assert ("secret", "topics[0].questions[0] key") in got
    assert ("other_customer", "page key") in got
    never_echoes(findings, AWS)
    never_echoes(findings, "Globex_secret_plan")
    assert leak_scan.location_of(page, ["Globex_secret_plan", "note"]) == "?.?"


def test_mermaid_labels_are_scanned() -> None:
    page = brief()
    page["flow"]["source"] += '\n  X["Globex"]'
    assert ("other_customer", "flow.source") in {
        (f.kind, f.location) for f in scan(page)
    }
    page = brief()
    page["flow"]["source"] += f'\n  X["{AWS}"]'
    assert ("secret", "flow.source") in {(f.kind, f.location) for f in scan(page)}


def test_ordinary_non_latin_text_is_not_mixed_script() -> None:
    for value in (
        "Une r\u00e9ponse na\u00efve.",
        "\u041e\u0442\u0432\u0435\u0442 \u0434\u0430.",
        "\u0391\u03b8\u03ae\u03bd\u03b1 and Rome.",
        "Within 5 \u00b5s.",
    ):
        assert "mixed_script" not in {f.kind for f in scan(with_context(value))}, value


# --- the T6 round-2 review's probes (probe4.py), one row each -------------------

R2_REPO = RepoDocPages(
    enabled=True, customers=["Globex", "Acme", "Lilly"], deny_terms=["Zeus", "Gigli"]
)


def r2_scan(page: dict, md: str | None = None) -> list[Finding]:
    return scan_brief(page, md, repo=R2_REPO, hosts=set(), audience_customer="Acme")


# Characters that look blank or vanish (1, 2): inside a name, inside a key.
R2_INVISIBLE = [
    0x3164, 0x115F, 0x2800, 0xFFA0, 0x1160, 0x2062, 0x180E, 0x200A, 0x2009,
    0x202F, 0x205F, 0x3000, 0x0E33, 0x16FE4, 0x1D159, 0x1D15A, 0x2028, 0x2029,
    0x0085, 0x0000, 0x0008, 0x001B, 0x007F, 0x0300, 0x0336, 0x20E3, 0x1AB0,
    0xE000,
]  # fmt: skip


@pytest.mark.parametrize("cp", R2_INVISIBLE, ids=[f"U+{c:04X}" for c in R2_INVISIBLE])
def test_r2_an_invisible_character_hides_nothing(cp: int) -> None:
    ch = chr(cp)
    name = r2_scan(with_context(f"We asked Glo{ch}bex."))
    # U+0E33 (a Thai letter) inside a Latin word is mixed_script instead.
    assert {"other_customer", "mixed_script"} & {f.kind for f in name}, name
    key = r2_scan(with_context(f"key AKIA{ch}IOSFODNN7EXAMPLQ"))
    assert leak_scan.withheld(key), key
    never_echoes(name + key, "AKIAIOSFODNN7EXAMPLQ")


def _bold(text: str) -> str:
    out = []
    for c in text:
        if c.isupper():
            out.append(chr(0x1D400 + ord(c) - 65))
        elif c.islower():
            out.append(chr(0x1D41A + ord(c) - 97))
        else:
            out.append(chr(0x1D7CE + ord(c) - 48) if c.isdigit() else c)
    return "".join(out)


R2_HARD = [
    ("dotless i", "We asked L\u0131lly.", "other_customer"),
    ("script g (3)", "Project Gi\u0261li.", "denied_term"),
    ("roman numeral l", "We asked Li\u217c\u217cy.", "other_customer"),
    ("math bold name", f"We asked {_bold('Globex')}.", "other_customer"),
    ("math bold key", f"key {_bold('AKIAIOSFODNN7EXAMPLQ')}", "secret"),
    ("armenian o", "We asked Gl\u0585bex.", "other_customer"),
    ("cherokee Z", "Project \u13c3eus.", "denied_term"),
    ("small capital G (3)", "We asked \u0262lobex.", "other_customer"),
    ("cyrillic e", "We asked Glob\u0435x.", "other_customer"),
    ("circled letters", "We asked \u24bc\u24db\u24de\u24d1\u24d4\u24e7.", "other_customer"),  # noqa: E501
    ("regional indicators", "We asked \U0001f1ec\U0001f1f1\U0001f1f4\U0001f1e7"
     "\U0001f1ea\U0001f1fd.", "other_customer"),
    # UTS #39's prototype for Greek iota is `l`, not `I`: the key shape
    # fails, the word is mixed (hard).
    ("greek key letters", "key \u0391\u039a\u0399\u0391IOSFODNN7EXAMPLQ", "mixed_script"),  # noqa: E501
    ("combining dot (1)", "We asked Gl\u022fbex.", "other_customer"),
    ("combining acute (1)", "We asked Gl\u00f3bex.", "other_customer"),
    ("grave (1)", "We asked Gl\u00f2bex.", "other_customer"),
    ("strike-through (1)", "We asked G\u0336lobex.", "other_customer"),
    ("marks inside a key (1)", "key AKIA\u0301IOSF\u0300ODNN7EXAMPLQ", "secret"),
    ("fullwidth digits ssn", "SSN \uff11\uff12\uff13-45-6789", "personal_data"),
    ("arabic-indic ssn", "SSN \u0661\u0662\u0663-\u0664\u0665-\u0666\u0667"
     "\u0668\u0669", "personal_data"),
    ("arabic-indic phone", "Call \u0664\u0661\u0665-555-0132", "personal_data"),
    ("superscript phone", "Call \u2074\u00b9\u2075-555-0132", "personal_data"),
    ("fullwidth hyphen ssn (4)", "SSN 123\uff0d45\uff0d6789", "personal_data"),
    ("en dash ssn (4)", "SSN 123\u201345\u20136789", "personal_data"),
    ("minus sign ssn (4)", "SSN 123\u221245\u22126789", "personal_data"),
    ("spaced ssn (4)", "SSN 123 45 6789", "personal_data"),
    ("dotted ssn (4)", "SSN 123.45.6789", "personal_data"),
    ("bare ssn (4)", "SSN 123456789", "personal_data"),
    ("nbsp phone", "Call 415\u00a0555\u00a00132", "personal_data"),
    ("own name with an acute (1)", "We asked A\u0107me and Glob\u00e9x.", "other_customer"),  # noqa: E501
]  # fmt: skip


@pytest.mark.parametrize(("row", "value", "kind"), R2_HARD, ids=[r[0] for r in R2_HARD])
def test_r2_look_alikes_marks_and_folds(row: str, value: str, kind: str) -> None:
    findings = r2_scan(with_context(value))
    assert kind in {f.kind for f in findings}, (row, findings)
    assert leak_scan.withheld(findings)
    never_echoes(findings, value)


def test_r2_the_vendored_table_names_its_source() -> None:
    from switchboard.docpages import confusables_latin

    assert confusables_latin.SOURCE.startswith("UTS #39 confusables.txt 18.0.0")
    assert len(confusables_latin.NON_ASCII) > 1500
    assert all(
        t.isascii() and t.isalnum() for t in confusables_latin.NON_ASCII.values()
    )
    assert set(map(chr, confusables_latin.ASCII)) == set("01Im|")


# Pinned residuals (soft or nothing): a whole word in another script reads
# as that script, not as a disguise. Follow-up in the report.
R2_RESIDUAL = [
    ("all-cyrillic transliteration", "We asked \u0413\u043b\u043e\u0431\u0435\u043a\u0441."),  # noqa: E501
    ("all-cyrillic own-name look-alike", "We asked \u0410\u0441\u043c\u0435."),
    ("greek and cyrillic Zeus", "Project \u0396\u0435\u0438\u0455."),
    ("all-cyrillic look-alike word", "Project \u0455\u0435\u0438\u0455"),
]  # fmt: skip


@pytest.mark.parametrize(("row", "value"), R2_RESIDUAL, ids=[r[0] for r in R2_RESIDUAL])
def test_r2_pinned_residuals(row: str, value: str) -> None:
    assert not leak_scan.withheld(r2_scan(with_context(value))), row


# Item 7 and 8: ordinary text that must never be withheld.
R2_ORDINARY = [
    "Ask M\u00fcller about Stra\u00dfe.",
    "The \u0395\u03bb\u03bb\u03b7\u03bd\u03b9\u03ba\u03ac team and the English one.",
    "\u041a\u0438\u0457\u0432 office (Kyiv).",
    "API\u9023\u643a\u306e\u78ba\u8a8d",
    "\u4f7f\u7528API\u63a5\u53e3",
    "\uc0bc\uc131Pay \uc0ac\uc6a9",
    "\u0421\u0431\u0435\u0440 ID",
    "\u03b1-test and \u03b2-release",
    "\u03b1\u03b2test",
    "a 10k\u03a9 resistor",
    "a 10k\u2126 resistor",
    "3 \u00c5",
    "the \ufb01nal call",
    "\u0130stanbul office",
    "Nguy\u1ec5n V\u0103n",
    "\u0141\u00f3d\u017a",
    "x\u00b2 growth",
    "\u03c0day",
    "great \U0001f44d",
    "20\u00b0C",
    "50\u00b5s",
    "\u0394t of 5",
    "Wi-Fi \u041a\u0438\u0457\u0432-office",
    "UPI\u092a\u0947\u092e\u0947\u0902\u091f",
    "Upgrade to v12.4.1 then 2026-11-12",
    "From 2026-11-12 to 2027-01-31",
    "+1234 5678 users",
    "growth of +12 345 678 in revenue",
    "+15.5% (2025-2026)",
    "ISBN 978-0-306-40615-7",
    "+08:00 to 17:30",
    "+1,234,567.89 EUR",
    "123e4567-e89b-12d3-a456-426614174000",
    "10115 10117 10119 10178",
    "2019 2020 2021 2022",
]


@pytest.mark.parametrize("value", R2_ORDINARY)
def test_r2_ordinary_text_is_never_withheld(value: str) -> None:
    findings = r2_scan(with_context(value))
    assert not leak_scan.withheld(findings), (value, findings)


# Pinned: a grouped 16-digit number that passes Luhn reads as a card (these
# two are the published test cards' shape); hard by design.
@pytest.mark.parametrize("value", ["Order 4242 4242 4242 4242", "1234-5678-9012-3452"])
def test_r2_a_luhn_valid_grouped_number_is_a_card(value: str) -> None:
    assert "personal_data" in {f.kind for f in r2_scan(with_context(value))}


R2_MARKDOWN = [
    ("aws 4 lines", "- AKIA\n- IOSF\n- ODNN\n- 7EXAMPLQ\n", "secret"),
    ("aws 5 lines", "AKIAI\nOSFOD\nNN7EX\nAMPLQ\n", "secret"),
    ("aws split 10/10", "AKIAIOSFOD\nNN7EXAMPLQ\n", "secret"),
    ("aws in two fences (6)", "```\nAKIAIOSFOD\n```\n```\nNN7EXAMPLQ\n```\n", "secret"),
    ("aws across fence lines", "```\nAKIAIOSF\nODNN7EXAMPLQ\n```", "secret"),
    ("aws with blank lines", "AKIAIOSF\n\n\n\nODNN7EXAMPLQ", "secret"),
    ("aws split by a comment (6)", "AKIAIOSF<!-- -->ODNN7EXAMPLQ", "secret"),
    ("aws split by **", "AKIAIOSF**ODNN7EXAMPLQ", "secret"),
    ("aws split by _ (6)", "AKIA_IOSF_ODNN_7EXA_MPLQ", "secret"),
    ("aws split by a backslash (6)", "AKIA\\IOSFODNN7EXAMPLQ", "secret"),
    ("aws split by <br> (6)", "AKIAIOSF<br>ODNN7EXAMPLQ", "secret"),
    ("aws dashed (6)", "AKIA-IOSF-ODNN-7EXA-MPLQ", "secret"),
    ("aws 1-char chunks (5)", " ".join("AKIAIOSFODNN7EXAMPLQ"), "secret"),
    ("aws 2-char chunks (5)", " ".join("AKIAIOSFODNN7EXAMPLQ"[i : i + 2]
                                       for i in range(0, 20, 2)), "secret"),
    ("ghp over 4 lines", "ghp_" + "\n".join(["aB3dE5gH9k"] * 4)[:43], "secret"),
    ("ssn over 3 lines (4)", "123\n45\n6789", "personal_data"),
    ("ssn spaced (4)", "SSN 123 45 6789", "personal_data"),
    ("email over 2 lines", "jane.doe@\nglobexmail.com", "personal_data"),
    ("email over 3 lines", "jane\n.doe@glob\nexmail.com", "personal_data"),
    ("name over 3 lines", "Gl\no\nbex", "other_customer"),
    ("pem header over 2 lines", "-----BEGIN RSA PRIVATE\nKEY-----", "secret"),
    ("jwt over 4 lines", "eyJhbGciOiJIUzI1NiJ9.\neyJzdWIiOiIxMjM0NTY3ODkwIn0\n"
     ".abcdefghij\nklmnop", "secret"),
]  # fmt: skip


@pytest.mark.parametrize(
    ("row", "md", "kind"), R2_MARKDOWN, ids=[r[0] for r in R2_MARKDOWN]
)
def test_r2_markdown_joins(row: str, md: str, kind: str) -> None:
    findings = r2_scan(brief(), md)
    assert kind in {f.kind for f in findings}, (row, findings)
    never_echoes(findings, "AKIAIOSFODNN7EXAMPLQ")


def test_r2_pinned_reversed_halves() -> None:
    """Residual: a key whose halves are swapped is not a key shape."""
    findings = r2_scan(brief(), "ODNN7EXAMPLQ\nAKIAIOSF")
    assert "secret" not in {f.kind for f in findings}


def test_r2_json_joins_at_line_and_paragraph_separators() -> None:
    for sep in ("\u2028", "\u2029"):
        assert "other_customer" in {
            f.kind for f in r2_scan(with_context(f"We asked Glo{sep}bex."))
        }


R2_COST = [
    ("AKIA chunks", "AKIA " * 80000),
    ("a b c", "a " * 200000),
    ("lines of eyJ", "eyJ\n" * 100000),
    ("distinct lines", "\n".join(f"line {i} x" for i in range(40000))),
    ("plus signs", "+1 " * 130000),
    ("grouped digits", "1234 " * 80000),
    ("non-ascii words", "Glo\u0431ex " * 55000),
    ("sk- chunks", "sk- " * 100000),
]


@pytest.mark.parametrize(("row", "md"), R2_COST, ids=[r[0] for r in R2_COST])
def test_r2_cost(row: str, md: str) -> None:
    start = time.process_time()
    scan_brief(brief(), md, repo=R2_REPO, hosts={"a.b"}, audience_customer="Acme")
    assert time.process_time() - start < 20, row


def test_r2_cost_of_full_json_strings() -> None:
    page = brief()
    for q in page["topics"][0]["questions"]:
        for k in ("context", "backup", "why_it_matters", "recommendation"):
            q[k] = "AKIA x " * 580
    start = time.process_time()
    r2_scan(page)
    assert time.process_time() - start < 5


def test_the_classes_are_the_r29_table() -> None:
    hard = {"secret", "personal_data", "other_customer", "denied_term"}
    hard |= {"mixed_script"}  # T6 review C2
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


def test_a_longer_other_customer_survives_the_own_name() -> None:
    """T6 review I1: own "Acme", other "Acme Bank": "Acme Bank" is another
    customer; own "Acme Bank", other "Acme": "Acme Bank" is the own one."""
    repo = RepoDocPages(enabled=True, customers=["Acme", "Acme Bank"])
    page = with_context("Like Acme Bank did.")
    got = scan_brief(page, None, repo=repo, hosts=set(), audience_customer="Acme")
    assert {(f.kind, f.location) for f in got} == {("other_customer", "Q1 context")}
    got = scan_brief(
        with_context("Acme asked, and so did Acme."), None,
        repo=repo, hosts=set(), audience_customer="Acme",
    )  # fmt: skip
    assert got == []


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
    # The same id elsewhere is not excused by the example (T6 review)...
    page2 = copy.deepcopy(page)
    page2["lead"] = "Account ACC12345X was late."
    assert [(f.kind, f.location) for f in scan(page2)] == [("real_looking_id", "lead")]
    page3 = copy.deepcopy(page)
    page3["topics"][0]["questions"][0]["context"] = "Loan 1234567 is late."
    assert [(f.kind, f.location) for f in scan(page3)] == [
        ("real_looking_id", "Q1 context")
    ]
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
    "unit",
    ["a", "1-", "a:", "a/", "a.", "aB", "a_", "1.", "@a", "x" * 79 + "\n",
     "ab ", "A1 ", "- x\n", "a.b ", "x@" + "y" * 150, "1 dot "],
)  # fmt: skip
def test_a_hostile_input_finishes_quickly(unit: str) -> None:
    """Failure mode 14: 400 KB of a pattern's worst case, linear time."""
    md = unit * (400_000 // len(unit))
    page = with_context(md[:4096])
    start = time.process_time()
    scan(page, md)
    scan_team(page, md)
    assert time.process_time() - start < 10, unit


def test_the_largest_valid_markdown_is_scanned_in_linear_work(monkeypatch) -> None:
    """The most a page can render is SCAN_MAX of Markdown (twice the contract's
    reply cap). Work, not wall clock: each distinct line is judged once, and the
    expensive row scans run a bounded number of times (lines + a few joins)."""
    calls = {"n": 0}
    real = leak_scan._hard_rows

    def counting(text, rules):
        calls["n"] += 1
        return real(text, rules)

    monkeypatch.setattr(leak_scan, "_hard_rows", counting)
    line = "- item {} for row {}"
    lines, size, i = [], 0, 0
    while size < leak_scan.SCAN_MAX - 64:
        lines.append(line.format(i, i * 7))
        size += len(lines[-1]) + 1
        i += 1
    md = "\n".join(lines)
    assert len(md) <= leak_scan.SCAN_MAX
    found = scan(brief(), md)
    assert not leak_scan.withheld(found)
    assert calls["n"] <= len(lines) + 20 + 200  # per line, joins, JSON leaves
    calls["n"] = 0
    assert not scan_team(brief(), md)
    assert calls["n"] == 0  # the team leg never runs the R29 rows


def test_over_bound_input_is_withheld_at_once() -> None:
    big = "x\n" * (leak_scan.SCAN_MAX // 2 + 1)
    start = time.process_time()
    found = scan(brief(), big)
    team = scan_team(brief(), big)
    assert time.process_time() - start < 0.1
    for got in (found, team):
        assert [(f.kind, f.location, f.hard) for f in got] == [
            ("too_large", "markdown", True)
        ]
    assert leak_scan.kinds(found) == ["too_large"]
    page = with_context("y")
    page["topics"][0]["questions"][0]["backup"] = "z" * (leak_scan.SCAN_MAX + 1)
    start = time.process_time()
    got = scan(page, None)
    assert time.process_time() - start < 0.1
    assert [(f.kind, f.location) for f in got] == [("too_large", "json")]
    assert "z" * 20 not in repr(got)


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
