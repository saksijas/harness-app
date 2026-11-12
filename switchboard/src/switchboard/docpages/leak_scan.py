"""The outside scan for doc pages (087 T6; spec §6, R29-R31).

A questions brief is the one page made to leave the building: product
people, a customer or a partner read it. Before it is written, every string
of its JSON and its rendered Markdown pass the R29 table. The other three
pages are for the team and get the `secret` rows only (:func:`scan_team`).

Failure modes this guards (spec §6, written before the code):
1. code, file or table names a product person cannot read (`code_term`);
2. a secret or a token from a file the doc named (`secret`);
3. an internal host, a tailnet name, a private IP, the dashboard's own URL
   (`internal_host`);
4. another customer's name (`other_customer`) or a denied codename
   (`denied_term`);
5. production data: emails, phone numbers, real-looking ids
   (`personal_data`, `real_looking_id`);
7. the scan's own report repeating what it found: a :class:`Finding` holds
   a kind, a location and a class, never the match, and a location is built
   from Core's field names and a checked question id, never from the text;
8. a finding "fixed" by redaction: nothing here edits the text, the caller
   withholds (hard) or bans export (soft);
and its own: an escaped or zero-width-split token (each string is also
scanned unescaped and NFKC-folded, and a token split across a line break is
joined for the secret rows), a token split across two fields (the Markdown
leg), and an input that makes a regex backtrack (every token is found with a
linear pattern and judged in Python).

Reused, never copied: `exfil_scan.scan_published` (provider keys, private
keys, credential assignments, encoded secrets, entropy), `wiki/refs`
`SECRET_SHAPES` and `PII_SHAPES`, and `pr_review.guard`'s SSN shape.
"""

from __future__ import annotations

import ipaddress
import itertools
import re
import unicodedata
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel

from switchboard.config import RepoDocPages
from switchboard.docpages.contract import QUESTION_ID
from switchboard.pr_review import guard
from switchboard.wiki import refs
from switchboard.workflow import exfil_scan

KINDS = (
    "secret",
    "personal_data",
    "internal_host",
    "real_looking_id",
    "other_customer",
    "denied_term",
    "code_term",
)
HARD = frozenset({"secret", "personal_data", "other_customer", "denied_term"})
SOFT = frozenset(KINDS) - HARD

# Keys whose values the schema fixes (literals, checked ids) or Core stamps:
# the hard rows still read them, the soft rows do not (a sha is not an id a
# customer reads, the schema id is not a code term).
STRUCTURAL = frozenset({"schema", "page", "type", "kind", "id", "ref", "tone"})
META = "meta"

_SSN = dict(guard._PATTERNS)["ssn"]
_SECRET_SHAPES = tuple(rx for _name, rx in refs.SECRET_SHAPES)
_EMAIL = dict(refs.PII_SHAPES)["email"]
_PII_SHAPES = (*(rx for name, rx in refs.PII_SHAPES if name != "email"), _SSN)
# The email shape scans to the end of a long `@`-less run from every start
# (quadratic); it is run only on a window around each `@` (an address's
# local part is at most 64 characters, its domain 255).
EMAIL_WINDOW = 320
AT_MAX = 2000
_JOIN = re.compile(r"\s*\n\s*")

# internal_host
_SCHEME = re.compile(r"://|(?i:\b(?:javascript|vbscript|mailto):)")
_WWW = re.compile(r"(?i)\bwww\.[a-z0-9]")
_GITHUB_ORG = re.compile(r"(?i)\bgithub\.com/[a-z0-9]")
_LOCALHOST = re.compile(r"(?i)\blocalhost\b")
# Tokens are found with one character class each (linear, no backtracking)
# and judged in Python.
_DOTTED = re.compile(r"[A-Za-z0-9.-]+")
_IPV4 = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")
_IPV6 = re.compile(r"[0-9A-Fa-f:.%]+")
INTERNAL_SUFFIXES = (".local", ".internal", ".lan", ".corp", ".ts.net")

# real_looking_id
_DIGITS = re.compile(r"\d{6,}")
_ALNUM_TOKEN = re.compile(r"[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*")
ID_MIN = 8

# code_term
_BACKTICK = "`"
_PATHISH = re.compile(r"[\w.~/-]+")
_EXTENSION = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,5}$")
_WORD = re.compile(r"[A-Za-z0-9_]+")
_SNAKE = re.compile(r"[A-Za-z0-9]_[A-Za-z0-9]")
_CAMEL = re.compile(r"[a-z]+[A-Z]")
_QUALIFIED = re.compile(r"[\w.]+")
_SEGMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SQL = re.compile(
    r"\b(?:SELECT|INSERT|DELETE\s+FROM|UPDATE\s+\w+\s+SET"
    r"|(?:CREATE|ALTER|DROP)\s+TABLE)\b"
)
# Ordinary words that look like code (the risk the brief names). Pinned by
# tests/test_087_leak_scan.py.
CAMEL_WORDS = frozenset(
    {"iPhone", "iPad", "iPadOS", "iOS", "iCloud", "iMac", "iPod", "macOS",
     "watchOS", "tvOS", "visionOS", "eBay", "eSIM", "eBook", "eBooks"}
)  # fmt: skip
DOTTED_WORDS = frozenset({"ph.d", "et.al", "vs", "etc", "approx"})


@dataclass(frozen=True)
class Finding:
    """A kind, where (a question id and a field, or a JSON path, or a
    Markdown line) and whether it withholds. Never the matched text."""

    kind: str
    location: str
    hard: bool

    def label(self) -> str:
        return f"{self.kind.replace('_', ' ')} in {self.location}"


def withheld(findings: Iterable[Finding]) -> bool:
    """A hard finding: the brief is not written (R30)."""
    return any(f.hard for f in findings)


def kinds(findings: Iterable[Finding]) -> list[str]:
    """The kinds, once each, in table order (what a withheld row lists)."""
    seen = {f.kind for f in findings}
    return [k for k in KINDS if k in seen]


def banner(findings: Sequence[Finding], *, shown: int = 5) -> str:
    """The banner Core renders over a soft-flagged brief (R30):
    "Not for sharing yet: 2 findings (internal host in Q3 context, code term
    in Q5 example)"."""
    n = len(findings)
    parts = ", ".join(f.label() for f in findings[:shown])
    more = f", and {n - shown} more" if n > shown else ""
    return f"Not for sharing yet: {n} finding{'' if n == 1 else 's'} ({parts}{more})"


# --- walking a page ----------------------------------------------------------------


@dataclass(frozen=True)
class _Leaf:
    path: tuple[str | int, ...]
    text: str
    location: str
    structural: bool  # a schema-fixed or Core-stamped value
    in_example: bool


def _dump(page: BaseModel | Mapping[str, Any]) -> Any:
    if isinstance(page, BaseModel):
        return page.model_dump(by_alias=True, mode="json")
    return page


def location_of(data: Any, path: Sequence[str | int]) -> str:
    """Where a string sits, for a person: `Q3 context`, `Q3 example`, or a
    JSON path (`before_call.known_today[0].text`). A question's id names it
    only when it has the question-id shape, so a model-written id can never
    carry text into a report."""
    parts = list(path)
    node = data
    for i, part in enumerate(parts):
        if (
            isinstance(node, Mapping)
            and "question" in node
            and "assumed_answer" in node
            and i < len(parts)
        ):
            qid = node.get("id")
            if isinstance(qid, str) and QUESTION_ID.fullmatch(qid):
                return f"{qid} {parts[i]}"
            break
        try:
            node = node[part]
        except (KeyError, IndexError, TypeError):
            break
    out = ""
    for part in parts:
        out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else part)
    return out or "page"


def _leaves(data: Any) -> Iterator[_Leaf]:
    def walk(
        node: Any, path: tuple[str | int, ...], structural: bool, example: bool
    ) -> Iterator[_Leaf]:
        if isinstance(node, str):
            yield _Leaf(path, node, location_of(data, path), structural, example)
        elif isinstance(node, Mapping):
            here = example or node.get("type") == "example"
            for key, value in node.items():
                k = str(key)
                fixed = structural or k in STRUCTURAL or (not path and k == META)
                yield from walk(value, (*path, k), fixed, here)
        elif isinstance(node, list | tuple):
            for i, value in enumerate(node):
                yield from walk(value, (*path, i), structural, example)

    yield from walk(data, (), False, False)


# --- the rows ----------------------------------------------------------------------


def _forms(text: str) -> list[str]:
    """The text as written, with Core's Markdown escaping and zero-width
    characters undone, and NFKC-folded (fullwidth letters)."""
    plain = exfil_scan._unescaped(text)
    out: list[str] = []
    for form in (
        text,
        plain,
        unicodedata.normalize("NFKC", text),
        unicodedata.normalize("NFKC", plain),
    ):
        if form not in out:
            out.append(form)
    return out


def _secret(texts: list[tuple[str, str]]) -> set[str]:
    """Locations with a secret: `scan_published` (its labels are our
    locations, never the text) and the wiki's shapes, also on the text with
    line breaks joined (a token split across a Markdown line break)."""
    # scan_published reports its label masked; ours are Core's field paths,
    # mapped back so a mask can never change which field is named.
    back = {exfil_scan.mask(loc): loc for loc, _text in texts}
    hit = {back.get(f.path, f.path) for f in exfil_scan.scan_published(texts).findings}
    for loc, text in texts:
        if loc in hit:
            continue
        joined = _JOIN.sub("", text)
        if any(rx.search(t) for rx in _SECRET_SHAPES for t in (text, joined)):
            hit.add(loc)
    return hit


def _personal(text: str) -> bool:
    joined = _JOIN.sub("", text)
    if _SSN.search(joined):
        return True
    return _email(text) or any(rx.search(text) for rx in _PII_SHAPES)


def _email(text: str) -> bool:
    at = text.find("@")
    seen = 0
    while at >= 0:
        seen += 1
        if seen > AT_MAX:  # fail closed: that many `@` is not prose
            return True
        if _EMAIL.search(text[max(0, at - EMAIL_WINDOW) : at + EMAIL_WINDOW]):
            return True
        at = text.find("@", at + 1)
    return False


def _term_pattern(term: str) -> re.Pattern[str] | None:
    term = " ".join(term.split())
    if not term:
        return None
    body = r"\s+".join(re.escape(w) for w in term.split(" "))
    return re.compile(rf"(?<!\w){body}(?!\w)", re.IGNORECASE)


def _blank(text: str, pattern: re.Pattern[str] | None) -> str:
    return text if pattern is None else pattern.sub(" ", text)


def _internal_host(text: str, hosts: Sequence[str]) -> bool:
    if _SCHEME.search(text) or _WWW.search(text) or _GITHUB_ORG.search(text):
        return True
    if _LOCALHOST.search(text):
        return True
    for m in _DOTTED.finditer(text):
        token = m.group(0).lower().strip("-.")
        if "." not in token:
            continue
        if _IPV4.fullmatch(token):
            return True
        if token.endswith(INTERNAL_SUFFIXES):
            return True
        if any(token == h or token.endswith("." + h) for h in hosts):
            return True
    for m in _IPV6.finditer(text):
        token = m.group(0).strip(".").split("%", 1)[0]
        if token.count(":") >= 2 and ("::" in token or token.count(":") == 7):
            try:
                ipaddress.ip_address(token)
            except ValueError:
                continue
            return True
    return any(
        re.search(rf"(?i)(?<![\w.-]){re.escape(h)}(?![\w-])", text)
        for h in hosts
        if "." not in h
    )


def _id_tokens(text: str) -> set[str]:
    out = {m.group(0) for m in _DIGITS.finditer(text)}
    for m in _ALNUM_TOKEN.finditer(text):
        token = m.group(0)
        chars = [c for c in token if c.isalnum()]
        if (
            len(chars) >= ID_MIN
            and any(c.isalpha() for c in chars)
            and any(c.isdigit() for c in chars)
        ):
            out.add(token)
    return out


def _code_term(text: str) -> bool:
    if _BACKTICK in text or _SQL.search(text):
        return True
    for m in _PATHISH.finditer(text):
        token = m.group(0).rstrip(".")
        if "/" in token and _EXTENSION.search(token.rsplit("/", 1)[-1]):
            return True
    for m in _WORD.finditer(text):
        word = m.group(0)
        if _SNAKE.search(word):
            return True
        if _CAMEL.match(word) and word not in CAMEL_WORDS:
            return True
    for m in _QUALIFIED.finditer(text):
        token = m.group(0).strip(".")
        parts = token.split(".")
        if len(parts) < 2 or not all(_SEGMENT.fullmatch(p) for p in parts):
            continue  # a number (3.5, §5.1), or a sentence's full stop
        if all(len(p) == 1 for p in parts):  # e.g, i.e, a.m, U.S
            continue
        if any(p[0].isupper() for p in parts[1:]):  # "here.Next": a typo
            continue
        if token.lower() in DOTTED_WORDS:
            continue
        return True
    return False


@dataclass(frozen=True)
class _Rules:
    hosts: tuple[str, ...]
    own: re.Pattern[str] | None
    others: tuple[re.Pattern[str], ...]
    denied: tuple[re.Pattern[str], ...]


def _rules(
    customers: Iterable[str],
    deny_terms: Iterable[str],
    hosts: Iterable[str],
    own: str | None,
) -> _Rules:
    own_key = " ".join((own or "").split()).casefold()
    others = tuple(
        p
        for c in customers
        if " ".join(c.split()).casefold() != own_key
        and (p := _term_pattern(c)) is not None
    )
    denied = tuple(p for t in deny_terms if (p := _term_pattern(t)) is not None)
    clean = tuple(sorted({h.strip().lower().rstrip(".") for h in hosts if h.strip()}))
    return _Rules(clean, _term_pattern(own or ""), others, denied)


def _hard_rows(text: str, rules: _Rules) -> list[str]:
    found: list[str] = []
    forms = _forms(text)
    if any(_personal(f) for f in forms):
        found.append("personal_data")
    unowned = [_blank(f, rules.own) for f in forms]
    if any(p.search(f) for p in rules.others for f in unowned):
        found.append("other_customer")
    if any(p.search(f) for p in rules.denied for f in forms):
        found.append("denied_term")
    return found


def _soft_rows(
    text: str, rules: _Rules, examples: set[str], in_example: bool
) -> list[str]:
    found: list[str] = []
    forms = _forms(text)
    if any(_internal_host(f, rules.hosts) for f in forms):
        found.append("internal_host")
    if not in_example and any(_id_tokens(f) - examples for f in forms):
        found.append("real_looking_id")
    if any(_code_term(f) for f in forms):
        found.append("code_term")
    return found


def _add(out: list[Finding], seen: set[tuple[str, str]], kind: str, loc: str) -> None:
    if (kind, loc) not in seen:
        seen.add((kind, loc))
        out.append(Finding(kind, loc, kind in HARD))


def _secret_texts(leaves: list[_Leaf]) -> list[tuple[str, str]]:
    return [(leaf.location, form) for leaf in leaves for form in _forms(leaf.text)]


def _order(findings: list[Finding]) -> list[Finding]:
    rank = {k: i for i, k in enumerate(KINDS)}
    return sorted(findings, key=lambda f: (not f.hard, rank[f.kind]))


# --- the two entry points ----------------------------------------------------------


def scan_brief(
    page: BaseModel | Mapping[str, Any],
    md: str | None,
    *,
    repo: RepoDocPages | None,
    hosts: Iterable[str],
    audience_customer: str | None,
) -> list[Finding]:
    """Every R29 row over every string of a questions brief's JSON, then
    over its rendered Markdown (a token split across two fields, or one the
    template's escaping exposed). `repo` is the repo's `RepoDocPages` (its
    `customers` and `deny_terms`; None: neither); `hosts` the dashboard's
    host, the repo's egress hosts (:func:`brief_hosts`); `audience_customer`
    the brief's own customer, whose name is not another customer's.

    A Markdown finding is kept only when the JSON leg has none of its kind:
    the class is per kind, so the outcome is the same and the banner does
    not count one fact twice."""
    customers = list(repo.customers) if repo is not None else []
    deny = list(repo.deny_terms) if repo is not None else []
    rules = _rules(customers, deny, hosts, audience_customer)
    data = _dump(page)
    leaves = list(_leaves(data))
    out: list[Finding] = []
    seen: set[tuple[str, str]] = set()

    secret_locs = _secret(_secret_texts(leaves))
    examples: set[str] = set()
    for leaf in leaves:
        if leaf.in_example:
            for form in _forms(leaf.text):
                examples |= _id_tokens(form)
    for leaf in leaves:
        if leaf.location in secret_locs:
            _add(out, seen, "secret", leaf.location)
        for kind in _hard_rows(leaf.text, rules):
            _add(out, seen, kind, leaf.location)
        if not leaf.structural:
            for kind in _soft_rows(leaf.text, rules, examples, leaf.in_example):
                _add(out, seen, kind, leaf.location)

    if md is not None:
        json_kinds = {f.kind for f in out}
        md_out: list[Finding] = []
        md_seen: set[tuple[str, str]] = set()
        stamped = _stamped(data)
        lines = md.splitlines() or [md]
        for loc in _md_secret(lines):
            _add(md_out, md_seen, "secret", loc)
        for no, line in enumerate(lines, 1):
            loc = _md_loc(no)
            for kind in _hard_rows(line, rules):
                _add(md_out, md_seen, kind, loc)
            soft_text = line
            for value in stamped:
                soft_text = soft_text.replace(value, " ")
            for kind in _soft_rows(soft_text, rules, examples, False):
                _add(md_out, md_seen, kind, loc)
        # A hard row split across lines (a name broken by a line wrap).
        flat = " ".join(lines)
        for kind in _hard_rows(flat, rules):
            if not any(f.kind == kind for f in md_out):
                _add(md_out, md_seen, kind, "markdown")
        out += [f for f in md_out if f.kind not in json_kinds]
    return _order(out)


def scan_team(
    page: BaseModel | Mapping[str, Any], md: str | None = None
) -> list[Finding]:
    """The `secret` rows only, for the briefing, the spec page and the
    review (R30): they are for the team, and a secret makes them withheld."""
    leaves = list(_leaves(_dump(page)))
    out: list[Finding] = []
    seen: set[tuple[str, str]] = set()
    for loc in _secret(_secret_texts(leaves)):
        _add(out, seen, "secret", loc)
    if md is not None and not out:
        for loc in _md_secret(md.splitlines() or [md]):
            _add(out, seen, "secret", loc)
    order = {leaf.location: i for i, leaf in enumerate(leaves)}
    return sorted(out, key=lambda f: (order.get(f.location, len(order)), f.location))


def _md_loc(no: int) -> str:
    return f"markdown line {no}"


def _md_secret(lines: list[str]) -> list[str]:
    """Markdown lines with a secret, in order; else `markdown` when a secret
    shape only appears with the line breaks joined (a token wrapped)."""
    texts = [(_md_loc(no), f) for no, line in enumerate(lines, 1) for f in _forms(line)]
    hit = _secret(texts)
    if hit:
        return [_md_loc(no) for no in range(1, len(lines) + 1) if _md_loc(no) in hit]
    # Two neighbouring lines joined (a token wrapped once), and all of them.
    kept = [line.strip() for line in lines if line.strip()]
    pairs = [a + b for a, b in itertools.pairwise(kept)]
    if _secret([("markdown", f) for text in pairs for f in _forms(text)]):
        return ["markdown"]
    whole = "".join(kept)  # the shapes only, as pr_review.guard joins
    if any(rx.search(f) for rx in _SECRET_SHAPES for f in _forms(whole)):
        return ["markdown"]
    return []


def _stamped(data: Any) -> list[str]:
    """Core's own values (meta: the sha, the path, the date, the owner),
    which the template may print and the soft rows must not judge."""
    meta = data.get(META) if isinstance(data, Mapping) else None
    if not isinstance(meta, Mapping):
        return []
    values = [v for v in meta.values() if isinstance(v, str) and v.strip()]
    return sorted(values, key=len, reverse=True)


def brief_hosts(web_base_url: str | None, egress_hosts: Iterable[str] = ()) -> set[str]:
    """The `hosts` for :func:`scan_brief`: the dashboard's own host (from
    `web_base_url`) and the repo's egress hosts. `github.com/<org>` and the
    internal suffixes are checked without being listed."""
    out = {h.strip().lower() for h in egress_hosts if h.strip()}
    if web_base_url:
        host = urlsplit(web_base_url).hostname
        if host:
            out.add(host.lower())
    return out
