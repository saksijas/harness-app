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

import bisect
import ipaddress
import itertools
import re
import unicodedata
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel

from switchboard.config import RepoDocPages
from switchboard.docpages import confusables_latin
from switchboard.docpages.contract import QUESTION_ID, REPLY_MAX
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
    "mixed_script",
    "code_term",
)
# mixed_script (T6 review C2): a word mixing Latin letters with another
# script's (`Globex` with a Cyrillic o, U+043E) is a disguise, never wording.
HARD = frozenset(
    {"secret", "personal_data", "other_customer", "denied_term", "mixed_script"}
)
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
# (quadratic); here an address is judged at each `@`: a local-part character
# before it and the domain shape after it (at most 255 characters).
_EMAIL_LOCAL = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._%+-"
)
_EMAIL_DOMAIN = re.compile(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")
DOMAIN_MAX = 255
# T6 review I3: an international phone (`+44 20 7946 0958`: 10 to 15 digits
# after a `+` that follows no word character or digit, and no `%` or count
# word after it: `+1234 5678 users` is a number) and a card number with
# separators that passes Luhn.
_INTL_PHONE = re.compile(r"(?<![\w+])\+\d[\d ().-]{8,24}\d(?![\d%])")
_PHONE_DIGITS = range(10, 16)
_COUNT_AFTER = re.compile(
    r"\s*(?:%|percent|users?|people|customers?|accounts?|rows?|items?|units?"
    r"|orders?|in\b|eur|usd|gbp|chf|k\b|m\b|bn\b)",
    re.IGNORECASE,
)
# T6 round 2 (4): an SSN with a space, a dot or no separator (3-2-4), never
# a number no SSN can be (area 000, 666 or 9xx; group 00; serial 0000).
_SSN_LOOSE = re.compile(r"(?<![\d-])(\d{3})[ .]?(\d{2})[ .]?(\d{4})(?![\d-])")
_CARD = re.compile(r"(?<!\d)\d{4}(?:[ -]\d{2,6}){2,4}(?!\d)")
# T6 review I4: an unquoted credential assignment (`Password=hunter2hunter2;`).
_BARE_CREDENTIAL = re.compile(
    r"(?i)\b(?:password|passwd|pwd|secret|token)\s*[:=]\s*([^\s;,'\"]{8,})"
)
_JOIN = re.compile(r"\s*\n\s*")
# T6 review I2: key shapes tried on short chunks joined (`_spaced_secret`).
_KEY_SHAPES = (
    *(rx for _name, rx in guard.SECRET_PATTERNS),
    dict(refs.SECRET_SHAPES)["linear-key"],
    dict(refs.SECRET_SHAPES)["jwt"],
)
_CHUNK = re.compile(r"[A-Za-z0-9_.-]{1,12}")
# T6 round 2 (5): chunks are joined from a token where a key can begin, up
# to this many characters (the longest key shape here is a GitHub PAT, 93).
JOINED_MAX = 96
# T6 review C1: every Default_Ignorable code point (and any other format
# character, category Cf) is dropped in one form: soft hyphen, the bidi
# marks and overrides, the invisible operators, the variation selectors,
# the combining grapheme joiner, the tags.
_IGNORABLE = dict.fromkeys(
    itertools.chain(
        (0x00AD, 0x034F, 0x061C, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x3164, 0xFEFF),
        (0xFFA0,),
        range(0x180B, 0x1810),
        range(0x200B, 0x2010),
        range(0x202A, 0x202F),
        range(0x2060, 0x2070),
        range(0xFE00, 0xFE10),
        range(0xFFF0, 0xFFF9),
        range(0x1BCA0, 0x1BCA4),
        range(0x1D173, 0x1D17B),
        range(0xE0000, 0xE1000),
        # T6 round 2 (2): blank-looking characters (braille blank, the
        # musical null and space notes) and the private-use areas.
        (0x2800, 0x1D159, 0x1D15A),
        range(0xE000, 0xF900),
        range(0xF0000, 0x110000),
    )
)
# All Cc but the tab and the line breaks Markdown keeps (T6 round 2, 2).
_IGNORABLE.update(dict.fromkeys(c for c in range(0x20) if c not in (9, 10, 13)))
_IGNORABLE.update(dict.fromkeys(range(0x7F, 0xA0)))
# A space other than U+0020 and U+00A0, or a line or paragraph separator,
# between two letters is dropped in one form (`Glo\u2009bex`).
_LETTER_GAP = re.compile(
    "(?<=[^\\W\\d_])[\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+(?=[^\\W\\d_])"
)
# T6 round 2 (4): dashes that read as `-`.
_DASHES = str.maketrans(
    dict.fromkeys(
        [*map(chr, range(0x2010, 0x2016)), "\u2212", "\ufe58", "\ufe63", "\uff0d"],
        "-",
    )
)
# T6 review C2 and round 2 (3): every character UTS #39 confuses with Latin
# letters or digits (vendored: docpages/confusables_latin.py), plus the
# small capitals it leaves out and the regional indicator letters.
_SMALL_CAPS = "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘʀꜱᴛᴜᴠᴡʏᴢ"
_SKELETON_MAP: dict[int, str] = {
    **{ord(c): t for c, t in zip(_SMALL_CAPS, "ABCDEFGHIJKLMNOPRSTUVWYZ", strict=True)},
    **{0x1F1E6 + i: chr(65 + i) for i in range(26)},
    **confusables_latin.NON_ASCII,
}
_SKELETON = str.maketrans(_SKELETON_MAP)
# UTS #39's ASCII sources (`0 1 I m |`), applied to both a name and the text
# before the loose name match (`_loose`).
_ASCII_SKELETON = str.maketrans(confusables_latin.ASCII)
# Full stops that read as `.` (ideographic and its halfwidth form; NFKC
# folds the fullwidth one).
_DOTS = str.maketrans({"\u3002": ".", "\uff61": ".", "\uff0e": "."})
# A unit with the micro sign (`50µs`, `3 µm`; NFKC reads µ as Greek mu).
_MICRO_UNIT = re.compile("\\d*[\u00b5\u03bc][A-Za-z]{0,2}")
# T6 round 2 (7): only scripts with letters that pass for Latin ones make a
# word mixed; another script's run is a word boundary, unless it is one or
# two letters inside a Latin word (`Glo\u0e33bex`).
LOOKALIKE_SCRIPTS = ("CYRILLIC", "GREEK", "ARMENIAN", "CHEROKEE", "COPTIC", "LISU")
SANDWICH_MAX = 2
GREEK_END_MAX = 2

# internal_host
_SCHEME = re.compile(r"://|(?i:\b(?:javascript|vbscript|mailto):)")
_WWW = re.compile(r"(?i)\bwww\.[a-z0-9]")
_GITHUB_ORG = re.compile(r"(?i)\bgithub\.com/[a-z0-9]")
_LOCALHOST = re.compile(r"(?i)\blocalhost\b")
# `db dot internal`: a host spelled out (cheap; soft).
_SPELLED_HOST = re.compile(r"(?i)(?<=[a-z0-9])\s+dot\s+(?:local|internal|lan|corp)\b")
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


# Ruling (087 fix-scan-cost): a page cannot be larger than the contract's
# reply cap (REPLY_MAX, 400 KB), and its Markdown and rendered text are
# derived from it, so twice that is generous headroom for templates and
# stamps. Anything larger is not a page: it is withheld at once, unscanned,
# so the cost of a scan is bounded by this constant, not by the caller.
SCAN_MAX = 2 * REPLY_MAX
TOO_LARGE = "too_large"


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
    return [k for k in (*KINDS, TOO_LARGE) if k in seen]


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


def _field_names() -> frozenset[str]:
    from switchboard.docpages import contract

    names: set[str] = set()
    for obj in vars(contract).values():
        if isinstance(obj, type) and issubclass(obj, BaseModel):
            for name, info in obj.model_fields.items():
                names.add(name)
                if info.alias:
                    names.add(info.alias)
    return frozenset(names)


# The contract's own field names: a key outside them (an unchecked page) is
# shown as `?` in a location, never as written (T6 review minor).
FIELD_NAMES = _field_names()
UNKNOWN_KEY = "?"


def _shown(part: str | int) -> str | int:
    if isinstance(part, int) or part in FIELD_NAMES:
        return part
    return UNKNOWN_KEY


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
                return f"{qid} {_shown(parts[i])}"
            break
        try:
            node = node[part]
        except (KeyError, IndexError, TypeError):
            break
    out = ""
    for part in map(_shown, parts):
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
                if k not in FIELD_NAMES:  # an unchecked page: the key is text
                    where = f"{location_of(data, path)} key" if path else "page key"
                    yield _Leaf((*path, k), k, where, False, here)
                fixed = structural or k in STRUCTURAL or (not path and k == META)
                yield from walk(value, (*path, k), fixed, here)
        elif isinstance(node, list | tuple):
            for i, value in enumerate(node):
                yield from walk(value, (*path, i), structural, example)

    yield from walk(data, (), False, False)


# --- the rows ----------------------------------------------------------------------


def _drop_ignorable(text: str) -> str:
    if text.isascii() and text.isprintable():
        return text
    text = text.translate(_IGNORABLE)
    return "".join(c for c in text if c < "\x80" or unicodedata.category(c) != "Cf")


def _drop_marks(text: str) -> str:
    """NFKD, every combining mark (Mn, Me) dropped, NFKC again (`Glòbex`,
    `G\u0336lobex`, `Aćme`)."""
    if text.isascii():
        return text
    decomposed = unicodedata.normalize("NFKD", text)
    kept = "".join(c for c in decomposed if unicodedata.category(c) not in ("Mn", "Me"))
    return unicodedata.normalize("NFKC", kept)


def _clean(text: str) -> str:
    """URL-decoded, ignorables dropped, combining marks dropped, NFKC-
    folded, look-alikes mapped to Latin, dashes read as `-` and ideographic
    full stops as `.`, odd spaces between two letters dropped."""
    if "%" in text:
        text = unquote(text)
    # The odd spaces go before NFKC, which reads most of them as U+0020.
    text = _drop_marks(_LETTER_GAP.sub("", _drop_ignorable(text)))
    return text.translate(_SKELETON).translate(_DOTS).translate(_DASHES)


def _loose(text: str) -> str:
    """The UTS #39 skeleton for a name match: :func:`_clean` (one side) then
    the ASCII sources mapped (`I`, `1`, `|` to `l`, `0` to `O`, `m` to `rn`)
    on both the name and the text, lower-cased."""
    return _clean(text).translate(_ASCII_SKELETON).lower()


def _forms(text: str) -> list[str]:
    """The text as written; with Core's Markdown escaping and HTML entities
    undone (`exfil_scan._unescaped`); NFKC-folded; and :func:`_clean`ed."""
    plain = exfil_scan._unescaped(text)
    out: list[str] = []
    for form in (
        text,
        plain,
        unicodedata.normalize("NFKC", plain),
        _clean(text),
        _clean(plain),
    ):
        if form not in out:
            out.append(form)
    return out


def _script(c: str) -> str:
    """LATIN, a look-alike script's name, or OTHER (any other letter)."""
    if c.isascii():
        return "LATIN"
    name = unicodedata.name(c, "")
    if "LATIN" in name:
        return "LATIN"
    first = name.split(" ", 1)[0]
    return first if first in LOOKALIKE_SCRIPTS else "OTHER"


def _mixed_word(word: str) -> bool:
    if word.isascii() or _MICRO_UNIT.fullmatch(word):
        return False
    letters = [(i, _script(c)) for i, c in enumerate(word) if c.isalpha()]
    if not letters:
        return False
    # A short run of another script between two Latin letters.
    runs: list[tuple[str, int, int]] = []  # (script, first, last) letter index
    for i, script in letters:
        if runs and runs[-1][0] == script and runs[-1][2] == i - 1:
            runs[-1] = (script, runs[-1][1], i)
        else:
            runs.append((script, i, i))
    for k in range(1, len(runs) - 1):
        script, first, last = runs[k]
        if (
            script != "LATIN"
            and last - first < SANDWICH_MAX
            and runs[k - 1][0] == "LATIN"
            and runs[k + 1][0] == "LATIN"
            and runs[k - 1][2] == first - 1
            and runs[k + 1][1] == last + 1
        ):
            return True
    scripts = {script for _i, script in letters} - {"OTHER"}
    if "LATIN" not in scripts or len(scripts) < 2:
        return False
    # One or two Greek letters at either end of a Latin word, as a unit or
    # a symbol (`10kΩ`, `Δt`, `πday`, alpha-beta then `test`). A disguised name is still
    # caught: the skeleton maps the Greek look-alikes before names match.
    if scripts == {"LATIN", "GREEK"}:
        greek = [k for k, run in enumerate(runs) if run[0] == "GREEK"]
        if len(greek) == 1 and greek[0] in (0, len(runs) - 1):
            first, last = runs[greek[0]][1:]
            if last - first < GREEK_END_MAX:
                return False
    return True


def _mixed_script(text: str) -> bool:
    """A word holding Latin letters and letters of a script with Latin
    look-alikes, after ignorables and combining marks are dropped and NFKC
    folds fullwidth Latin. Another script's run splits words (`API連携`,
    `삼성Pay`), except a short run inside a Latin word."""
    if text.isascii():
        return False
    folded = _drop_marks(_drop_ignorable(exfil_scan._unescaped(text)))
    return any(_mixed_word(m.group(0)) for m in re.finditer(r"\w+", folded))


# How each key shape in _KEY_SHAPES starts: a chunked key is joined only
# from a token where one of these can begin, so prose costs a prefix check.
KEY_PREFIXES = (
    "ghp_", "gho_", "ghs_", "ghu_", "ghr_", "github_pat_", "xoxa-", "xoxb-",
    "xoxp-", "xoxr-", "xoxe-", "xoxs-", "xapp-", "sk-", "AKIA", "ASIA",
    "lin_api_", "lin_oauth_", "eyJ",
)  # fmt: skip


_KEY_FIRST = frozenset(p[0] for p in KEY_PREFIXES)


_SHAPE_BY_NAME = {**dict(guard.SECRET_PATTERNS), **dict(refs.SECRET_SHAPES)}
# Which shapes a key with that prefix can be (anchored matches stay cheap).
_PREFIX_SHAPES: dict[str, tuple[re.Pattern[str], ...]] = {
    p: tuple(
        _SHAPE_BY_NAME[n]
        for n in (
            ("github-pat",) if p.startswith("github")
            else ("github-token",) if p.startswith("gh")
            else ("slack-token",) if p.startswith("xox")
            else ("slack-app-token",) if p.startswith("xapp")
            else ("anthropic-key", "openai-key") if p.startswith("sk")
            else ("aws-access-key",) if p in ("AKIA", "ASIA")
            else ("linear-key",) if p.startswith("lin")
            else ("jwt",)
        )
    )
    for p in KEY_PREFIXES
}  # fmt: skip


def _may_start_key(joined: str) -> str | bool | None:
    """The key prefix `joined` starts with; False: it cannot start a key;
    None: too short to tell yet."""
    if joined[:1] not in _KEY_FIRST:
        return False
    short = False
    for p in KEY_PREFIXES:
        if joined.startswith(p):
            return p
        if p.startswith(joined):
            short = True
    return None if short else False


_SEPARATORS = str.maketrans("", "", "-_\\")
_COMPACT_PREFIXES = tuple((p.translate(_SEPARATORS), p) for p in KEY_PREFIXES)
_SEPARATED = re.compile(r"[A-Za-z0-9_\\-]{16,200}")


def _separated_secret(text: str) -> bool:
    """T6 round 2 (6): a key written with `-`, `_` or `\\` between its
    parts (`AKIA-IOSF-ODNN-7EXA-MPLQ`): the separators removed, and the
    key's own prefix put back, from a token where a key can begin."""
    for m in _SEPARATED.finditer(text):
        token = m.group(0)
        if not any(c in token for c in "-_\\"):
            continue
        compact = token.translate(_SEPARATORS)
        for short, prefix in _COMPACT_PREFIXES:
            if compact.startswith(short):
                candidate = prefix + compact[len(short) :]
                if any(rx.search(candidate) for rx in _KEY_SHAPES):
                    return True
    return False


def _spaced_secret(text: str) -> bool:
    """A key shape written in short chunks (`AKIA IOSF ODNN 7EXA MPLQ`, or
    table cells): short alphanumeric tokens joined, up to JOINED_MAX
    characters, from a token where a key's prefix can begin. (The AWS
    secret-key assignment and the private-key header are judged on the
    text as written.)"""
    tokens = text.split()
    n = len(tokens)
    for i in range(n):
        if not _CHUNK.fullmatch(tokens[i]):
            continue
        joined = tokens[i]
        start = _may_start_key(joined)
        if start is False:
            continue
        for j in range(i + 1, n):
            if (
                not _CHUNK.fullmatch(tokens[j])
                or len(joined) + len(tokens[j]) > JOINED_MAX
            ):
                break
            joined += tokens[j]
            if start is None:
                start = _may_start_key(joined)
                if start is False:
                    break
                if start is None:
                    continue
            # Anchored: the key starts at token i (a later start is its own i).
            if len(joined) >= 16 and any(
                rx.match(joined) for rx in _PREFIX_SHAPES[start]
            ):
                return True
    return False


def _secret(texts: list[tuple[str, str]]) -> set[str]:
    """Locations with a secret: `scan_published` (its labels are our
    locations, never the text) and the wiki's shapes, also on the text with
    line breaks joined (a token split across a Markdown line break)."""
    # scan_published reports its label masked; ours are Core's field paths,
    # mapped back so a mask can never change which field is named.
    back = {exfil_scan.mask(loc): loc for loc, _text in texts}
    pieces = [(loc, part) for loc, text in texts for part in _pieces(text)]
    hit = {back.get(f.path, f.path) for f in exfil_scan.scan_published(pieces).findings}
    for loc, text in texts:
        if loc in hit:
            continue
        joined = _JOIN.sub("", text)
        if (
            any(rx.search(t) for rx in _SECRET_SHAPES for t in (text, joined))
            or _bare_credential(text)
            or _spaced_secret(text)
            or _separated_secret(text)
        ):
            hit.add(loc)
    return hit


# exfil_scan's path-entropy pass searches the text before every blob, so a
# long line of blobs is quadratic there: a line longer than PIECE is fed to
# it in overlapping pieces (a secret shorter than OVERLAP is never cut).
PIECE = 8192
OVERLAP = 1024


def _pieces(text: str) -> list[str]:
    lines = text.splitlines()
    if all(len(line) <= PIECE for line in lines):
        return [text]
    out: list[str] = []
    step = PIECE - OVERLAP
    for line in lines:
        if len(line) <= PIECE:
            out.append(line)
        else:
            out += [line[i : i + PIECE] for i in range(0, len(line) - OVERLAP, step)]
    return out


def _bare_credential(text: str) -> bool:
    for m in _BARE_CREDENTIAL.finditer(text):
        value = m.group(1)
        if any(c.isdigit() for c in value) or any(c in "!@#$%^&*" for c in value):
            return True
    return False


def _personal(text: str) -> bool:
    joined = _JOIN.sub("", text)
    if _SSN.search(joined):
        return True
    if _email(text) or any(rx.search(text) for rx in _PII_SHAPES):
        return True
    return _intl_phone(text) or _card(text) or _ssn_loose(text)


def _ssn_loose(text: str) -> bool:
    for m in _SSN_LOOSE.finditer(text):
        area, group, serial = m.groups()
        if area in ("000", "666") or area[0] == "9":
            continue
        if group == "00" or serial == "0000":
            continue
        return True
    return False


def _email(text: str) -> bool:
    at = text.find("@")
    while at >= 0:
        if (
            at > 0
            and text[at - 1] in _EMAIL_LOCAL
            and _EMAIL_DOMAIN.match(text[at + 1 : at + 1 + DOMAIN_MAX + 1])
        ):
            return True
        at = text.find("@", at + 1)
    return False


def _intl_phone(text: str) -> bool:
    for m in _INTL_PHONE.finditer(text):
        if sum(c.isdigit() for c in m.group(0)) not in _PHONE_DIGITS:
            continue
        if _COUNT_AFTER.match(text, m.end()):
            continue
        return True
    return False


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def _card(text: str) -> bool:
    for m in _CARD.finditer(text):
        digits = "".join(c for c in m.group(0) if c.isdigit())
        if 13 <= len(digits) <= 19 and _luhn(digits):
            return True
    return False


def _term_pattern(term: str) -> re.Pattern[str] | None:
    term = " ".join(term.split())
    if not term:
        return None
    # Its words, joined by any run of spaces, `-`, `_` or `.` (or none:
    # `prod-db`, `prod db`, `prod_db`); bounded by anything but a letter
    # (`globex_prod`, `Globex2024` count).
    words = [w for w in re.split(r"[\s_.\-]+", term) if w]
    if not words:
        return None
    body = r"[\s_.\-]*".join(re.escape(w) for w in words)
    return re.compile(rf"(?<![^\W\d_]){body}(?![^\W\d_])", re.IGNORECASE)


def _other_customer(
    form: str,
    own_p: re.Pattern[str] | None,
    others: Sequence[re.Pattern[str]],
) -> bool:
    """T6 review I1: another customer's name, unless the match sits inside a
    longer match of the brief's own customer ("Acme" inside "Acme Bank")."""
    own = [m.span() for m in own_p.finditer(form)] if own_p else []
    for p in others:
        for m in p.finditer(form):
            s, e = m.span()
            if not any(os <= s and e <= oe and oe - os > e - s for os, oe in own):
                return True
    return False


def _internal_host(text: str, hosts: Sequence[str]) -> bool:
    if _SCHEME.search(text) or _WWW.search(text) or _GITHUB_ORG.search(text):
        return True
    if _LOCALHOST.search(text) or _SPELLED_HOST.search(text):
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
    # T6 round 2 (3): the same names as UTS #39 skeletons (`_loose`), matched
    # on the text's skeleton.
    own_loose: re.Pattern[str] | None = None
    others_loose: tuple[re.Pattern[str], ...] = ()
    denied_loose: tuple[re.Pattern[str], ...] = ()


def _rules(
    customers: Iterable[str],
    deny_terms: Iterable[str],
    hosts: Iterable[str],
    own: str | None,
) -> _Rules:
    own_key = " ".join((own or "").split()).casefold()
    other_names = [c for c in customers if " ".join(c.split()).casefold() != own_key]
    deny = list(deny_terms)

    def patterns(names: Iterable[str]) -> tuple[re.Pattern[str], ...]:
        return tuple(p for n in names if (p := _term_pattern(n)) is not None)

    clean = tuple(sorted({h.strip().lower().rstrip(".") for h in hosts if h.strip()}))
    return _Rules(
        clean,
        _term_pattern(own or ""),
        patterns(other_names),
        patterns(deny),
        _term_pattern(_loose(own or "")),
        patterns(_loose(n) for n in other_names),
        patterns(_loose(t) for t in deny),
    )


def _hard_rows(text: str, rules: _Rules) -> list[str]:
    found: list[str] = []
    forms = _forms(text)
    if any(_personal(f) for f in forms):
        found.append("personal_data")
    loose = _loose(text) if rules.others_loose or rules.denied_loose else ""
    if any(_other_customer(f, rules.own, rules.others) for f in forms) or (
        _other_customer(loose, rules.own_loose, rules.others_loose)
    ):
        found.append("other_customer")
    if any(p.search(f) for p in rules.denied for f in forms) or any(
        p.search(loose) for p in rules.denied_loose
    ):
        found.append("denied_term")
    if _mixed_script(text):
        found.append("mixed_script")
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


def _too_large(
    leaves: Sequence[_Leaf] | None, md: str | None
) -> list[Finding] | None:
    """A hard `too_large` finding (a location, never the text) when the JSON
    leaves or the Markdown pass SCAN_MAX; None when both fit. O(leaves)."""
    out: list[Finding] = []
    if leaves is not None and sum(len(x.text) for x in leaves) > SCAN_MAX:
        out.append(Finding(TOO_LARGE, "json", True))
    if md is not None and len(md) > SCAN_MAX:
        out.append(Finding(TOO_LARGE, "markdown", True))
    return out or None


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

    `page` should be the checked model (`contract.read` then `stamp`): T7
    passes nothing else. A raw dict (the Rule-of-Two probe) is walked as it
    is, and a key outside the contract's field names is scanned as text and
    shown as `?` in a location. The caller treats any exception raised here
    as `withheld` (fail closed).

    A soft Markdown finding is dropped when the JSON leg has one of its
    kind (the class is per kind, so the banner does not count one fact
    twice); a hard one is always listed."""
    customers = list(repo.customers) if repo is not None else []
    deny = list(repo.deny_terms) if repo is not None else []
    rules = _rules(customers, deny, hosts, audience_customer)
    data = _dump(page)
    leaves = list(_leaves(data))
    if (big := _too_large(leaves, md)) is not None:
        return big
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
            # An id is excused only inside an example block (T6 review).
            for kind in _soft_rows(leaf.text, rules, set(), leaf.in_example):
                _add(out, seen, kind, leaf.location)

    if md is not None:
        json_kinds = {f.kind for f in out}
        md_out: list[Finding] = []
        md_seen: set[tuple[str, str]] = set()
        stamped = _stamped(data)
        lines = [_unmarked(line) for line in md.splitlines() or [md]]
        for loc in _md_secret(lines):
            _add(md_out, md_seen, "secret", loc)
        rows: dict[str, list[str]] = {}  # a repeated line is judged once
        for no, line in enumerate(lines, 1):
            if line not in rows:
                soft_text = line
                for value in stamped:
                    soft_text = soft_text.replace(value, " ")
                rows[line] = _hard_rows(line, rules) + _soft_rows(
                    soft_text, rules, examples, False
                )
            for kind in rows[line]:
                _add(md_out, md_seen, kind, _md_loc(no))
        # A hard row split across lines: a name broken by a line wrap, with
        # or without a space (`Glo` / `bex`).
        kept = [line.strip() for line in lines if line.strip()]
        windows = ["".join(kept[i : i + 2]) for i in range(len(kept) - 1)]
        windows += ["".join(kept[i : i + 3]) for i in range(len(kept) - 2)]
        joined = [" ".join(kept), "\n".join(dict.fromkeys(windows))]
        for text in joined:
            for kind in _hard_rows(text, rules):
                if not any(f.kind == kind for f in md_out):
                    _add(md_out, md_seen, kind, "markdown")
        # A soft Markdown finding of a kind the JSON already has is not
        # counted twice; a hard one is always listed (one more place to fix).
        out += [f for f in md_out if f.hard or f.kind not in json_kinds]
    return _order(out)


def scan_team(
    page: BaseModel | Mapping[str, Any], md: str | None = None
) -> list[Finding]:
    """The `secret` rows only, for the briefing, the spec page and the
    review (R30): they are for the team, and a secret makes them withheld."""
    leaves = list(_leaves(_dump(page)))
    if (big := _too_large(leaves, md)) is not None:
        return big
    out: list[Finding] = []
    seen: set[tuple[str, str]] = set()
    for loc in _secret(_secret_texts(leaves)):
        _add(out, seen, "secret", loc)
    if md is not None:
        for loc in _md_secret([_unmarked(x) for x in md.splitlines() or [md]]):
            _add(out, seen, "secret", loc)
    order = {leaf.location: i for i, leaf in enumerate(leaves)}
    return sorted(out, key=lambda f: (order.get(f.location, len(order)), f.location))


def _md_loc(no: int) -> str:
    return f"markdown line {no}"


# Markdown markup at a line's start (headings, quotes, list items, task
# boxes) and table pipes, stripped before lines are joined (T6 review I2).
_MD_LEAD = re.compile(
    r"^\s*(?:#{1,6}\s+|>\s*|[-*+]\s+(?:\[[ xX]\]\s+)?|\d{1,3}[.)]\s+)*"
)
_MD_RULE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*$")


_MD_FENCE = re.compile(r"^\s*(?:`{3,}|~{3,})")
_MD_BREAK = re.compile(r"(?i)<br\s*/?>")


def _drop_comments(line: str) -> str:
    """`<!-- ... -->` removed (found with str.find: no backtracking)."""
    out, at = [], 0
    while (start := line.find("<!--", at)) >= 0:
        end = line.find("-->", start + 4)
        out.append(line[at:start])
        if end < 0:
            return "".join(out)
        at = end + 3
    out.append(line[at:])
    return "".join(out)


def _unmarked(line: str) -> str:
    """A Markdown line without its markup: rules, fences, list, quote and
    heading marks, table pipes, `**`, inline code marks, `<br>` and HTML
    comments (T6 round 2, 6), so neighbouring lines join cleanly."""
    if _MD_RULE.match(line) or _MD_FENCE.match(line):
        return ""
    line = _MD_LEAD.sub("", line, count=1)
    line = _MD_BREAK.sub("", _drop_comments(line))
    return line.replace("|", " ").replace("**", "").replace("`", "")


BLOCK_LINES = 1000


def _md_secret(lines: list[str]) -> list[str]:
    """Markdown lines (markup stripped) with a secret, in order; then
    `markdown` when a secret shows only with 2 or 3 neighbouring lines
    joined, or with the key-shape chunks of the whole text joined
    (`AKIA IOSF ...` across table cells or list items).

    The lines go to the scans in blocks (one call per block and form, a
    finding's line mapped back), never one call per line: a page of many
    short lines costs what one long text costs."""
    hit: set[int] = set()
    long_lines = {no for no, line in enumerate(lines, 1) if len(line) > PIECE}
    for no in long_lines:
        if _secret([("x", f) for f in _forms(lines[no - 1])]):
            hit.add(no)
    # A repeated line is scanned once; its finding marks every copy.
    first_of: dict[str, int] = {}
    for no, line in enumerate(lines, 1):
        first_of.setdefault(line, no)
    unique = [
        line if first_of[line] == no and no not in long_lines else ""
        for no, line in enumerate(lines, 1)
    ]
    for start in range(0, len(unique), BLOCK_LINES):
        text = "\n".join(unique[start : start + BLOCK_LINES])
        for form in _forms(text):
            hit |= {start + 1 + n for n in _secret_lines(form)}
    hit_text = {lines[no - 1] for no in hit if 1 <= no <= len(lines)}
    out = [_md_loc(no) for no, line in enumerate(lines, 1) if line in hit_text]
    kept = [line.strip() for line in lines if line.strip()]
    # Two and three neighbouring lines joined (each pair is the start of a
    # window); a line too long for the window scan (scanned alone above, in
    # pieces) breaks the chain.
    short = [line if len(line) <= PIECE else "" for line in kept]
    windows = ["".join(short[i : i + 3]) for i in range(len(short) - 1)]
    joined_windows = "\n".join(dict.fromkeys(windows))
    if any(_secret_lines(f) for f in _forms(joined_windows)):
        return [*out, "markdown"]
    whole = " ".join(kept)
    if any(_spaced_secret(f) for f in _forms(whole)):
        return [*out, "markdown"]
    # A shape split at a space over two lines (a PEM header).
    spaced_pairs = "\n".join(a + " " + b for a, b in itertools.pairwise(kept))
    if any(rx.search(f) for rx in _SECRET_SHAPES for f in _forms(spaced_pairs)):
        return [*out, "markdown"]
    joined = "".join(kept)  # the shapes only, as pr_review.guard joins
    if any(rx.search(f) for rx in _SECRET_SHAPES for f in _forms(joined)):
        return [*out, "markdown"]
    return out


def _secret_lines(text: str) -> set[int]:
    """0-based line offsets in `text` holding a secret: `scan_published`
    (its `line`) and the shapes and bare credentials (by match offset)."""
    found = {
        (f.line or 1) - 1 for f in exfil_scan.scan_published([("md", text)]).findings
    }
    starts = [0] + [m.end() for m in re.finditer("\n", text)]
    spans = [m.start() for rx in _SECRET_SHAPES for m in rx.finditer(text)]
    spans += [
        m.start()
        for m in _BARE_CREDENTIAL.finditer(text)
        if _bare_credential(m.group(0))
    ]
    found |= {bisect.bisect_right(starts, at) - 1 for at in spans}
    for i, line in enumerate(text.split("\n")):
        if _spaced_secret(line) or _separated_secret(line):
            found.add(i)
    return found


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
