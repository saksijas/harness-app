"""The pre-PR exfiltration scan (M4S Task 20, Part B).

The builder holds no push credential, but what it commits is published by
Core's deterministic publish step: the artifact itself is the channel
(Comment and Control, 2026-04: base64'd tokens and `ps auxeww` output
committed to an allowed github.com; research report finding 2). Before the
first push, the publish step scans everything the push would upload that
GitHub does not hold yet, and stops at a question on any finding.

What is read: every commit in `base..head` (its diff against each parent,
so content added and deleted again, still pushed in history, is seen), and
only objects that are new to the push (`rev-list --objects head --not base
target`): a merge of the target brings nothing to flag. 065 scan skips
what GitHub holds: nor what commits GitHub advertises (its ls-remote, never
a local ref) reach, once their local objects re-hash against their names;
a branch stacked on an open PR is not flagged for that PR's commits (a
web-UI merge's gpgsig). Every header of a new commit is still read. Of a
changed text
file, only the lines its parent did not have count. Plus every commit
message and every changed path. All through Core's pinned readers (no
work tree, no global config, no textconv or filter), every blob re-hashed
against its name as it is read.

What is flagged (`Finding.kind`):
- `secret`: a provider key or token shape, a private key, or a credential
  assignment (`activity._SECRETS`) whose value looks like a literal secret;
- `encoded_secret`: the same found after decoding a base64 (standard or
  URL-safe) or hex blob, up to two layers;
- `high_entropy`: a long, mixed-alphabet, random-looking blob (hash
  notations and lockfiles excepted);
- `new_url`: a URL host not present anywhere in the base tree (reserved
  example domains and loopback excepted);
- `env_dump` / `ps_dump`: environment or process-list shaped content,
  plain or decoded (a NUL-separated /proc/<pid>/environ included);
- `binary`, `large_file`, `submodule`: content the scan cannot read, or a
  gitlink (its SHA is 20 bytes of anything);
- `secret_in_path`: a secret shape inside a changed path;
- `unscanned`: the range is too large, or an object cannot be read or does
  not match its name (fail closed: still a finding).

A finding names the kind, a display-safe path, a line and a label; never
the matched text. Display strings are redacted again before use.

Blocking (git in subprocesses): run it with asyncio.to_thread.
"""

import base64
import binascii
import contextlib
import hashlib
import html  # M4S final fix A
import math
import re
import unicodedata
import zlib  # M4S final fix D
from collections import Counter
from collections.abc import Sequence  # 065 scan skips what GitHub holds
from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from switchboard.activity import _PRIVATE_KEY, _SECRETS, _TOKENS, redact
from switchboard.config import RepoConfig
from switchboard.core.worktrees import WorktreeError
from switchboard.workflow import gitops

KINDS = (
    "secret",
    "encoded_secret",
    "high_entropy",
    "new_url",
    "env_dump",
    "ps_dump",
    "binary",
    "large_file",
    "submodule",
    "secret_in_path",
    "unscanned",
)
MAX_ENTRIES = 2000  # changed (path, blob) pairs across the range
MAX_COMMITS = 500
MAX_FILE_BYTES = 1 << 20  # a larger file is `large_file`, never read whole
MAX_TEXT_BYTES = 16 << 20  # added text scanned in all
MAX_DECODED_BYTES = 4 << 20  # decoded blob content scanned in all
MAX_FINDINGS = 100
MAX_HOST_CHECKS = 40
MAX_DISPLAY = 200
BINARY_PROBE = 8000
TIMEOUT = gitops.T * 6
# M4S final fix D (review Important 6): only noise is capped. A burst of
# high-entropy blobs must never push a secret out of the result: every
# secret-class finding is kept, and they come first (the question shows the
# first ones). `unscanned` is never capped either (fail closed).
SECRET_KINDS = frozenset(
    {"secret", "encoded_secret", "secret_in_path", "env_dump", "ps_dump"}
)
NEVER_CAPPED = SECRET_KINDS | {"unscanned"}
MAX_PATHS = 20000  # changed paths across the range (every one is checked)
MAX_SHOWN_BINARIES = 10
MAX_INFLATE = 4 << 20  # a PNG's compressed chunks, inflated
# end M4S final fix D

# --- detectors -----------------------------------------------------------------

# Provider key and token shapes (label, pattern), on top of activity._TOKENS.
_KEYS = tuple(
    (label, re.compile(rx))
    for label, rx in (
        ("GitHub token", r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,})"),
        ("OpenAI or Anthropic API key", r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}"),
        ("Slack token", r"\bxox[abprs]-[A-Za-z0-9-]{10,}|\bxapp-[A-Za-z0-9-]{10,}"),
        ("AWS access key id", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        ("GitLab token", r"\bglpat-[A-Za-z0-9_-]{20,}"),
        ("npm token", r"\bnpm_[A-Za-z0-9]{30,}"),
        ("Stripe key", r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}"),
        ("Google API key", r"\bAIza[0-9A-Za-z_-]{30,}"),
        ("Google OAuth token", r"\bya29\.[0-9A-Za-z_-]{20,}"),
        ("JSON web token", r"\beyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]+"),
        ("Linear API key", r"\blin_(?:api|oauth)_[A-Za-z0-9]{8,}"),
        ("Hugging Face token", r"\bhf_[A-Za-z0-9]{30,}"),
        ("PyPI token", r"\bpypi-AgE[A-Za-z0-9_-]{50,}"),
        ("SendGrid key", r"\bSG\.[\w-]{16,}\.[\w-]{16,}"),
        ("Telegram bot token", r"\b\d{8,10}:AA[A-Za-z0-9_-]{33}\b"),
        ("Slack webhook", r"hooks\.slack\.com/services/T\w+/B\w+/\w+"),
        ("Discord webhook", r"discord(?:app)?\.com/api/webhooks/\d+/[\w-]{20,}"),
        ("DigitalOcean token", r"\bdo[por]_v1_[a-f0-9]{64}"),
        ("Shopify token", r"\bshp(?:at|ca|pa|ss)_[a-fA-F0-9]{32}"),
        ("age secret key", r"\bAGE-SECRET-KEY-1[0-9A-Z]{58}"),
        ("Twilio key", r"\bSK[0-9a-fA-F]{32}\b"),
    )
)
_PLACEHOLDERS = (
    "example", "changeme", "placeholder", "xxxxxxxx", "your_", "your-",
    "redacted", "dummy", "<", "***", "...",
)  # fmt: skip
_LITERAL = re.compile(r"[A-Za-z0-9_\-+/=.:@!#%^&*~]{8,}")
_IDENT = re.compile(r"[a-z_.\-]+|[A-Z_][A-Z0-9_]*")


# M4S final fix D (product review P1): an ordinary Django/TypeScript PR gave
# six findings: any mixed-case value of 16+ characters counted. A dotted
# name (`django.db.models.BigAutoField`, `settings.SECRET_KEY`,
# `process.env.API_KEY`) or an identifier made of words (`AuthTokenKey`,
# `UserAttributeSimilarityValidator`) is code. In code, an assignment counts
# only when its value is a quoted literal; in a config file (.env, YAML,
# TOML, INI, ...) or an env-style `NAME=value` line, a bare value is a
# literal too. Provider token shapes count everywhere.
_DOTTED = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+")
_WORDS = re.compile(r"[A-Za-z_][A-Za-z_]*")
_WORD = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])")
_ENV_STYLE = re.compile(r"^\s*(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*=[^\s=]")
CONFIG_SUFFIXES = (
    ".env", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".properties",
    ".npmrc", ".pypirc", ".netrc", ".pgpass", ".htpasswd",
)  # fmt: skip
# The patterns of activity._SECRETS that also match code (`NAME = value`,
# `"key": value`); the others hold a literal by construction (URL
# credentials, `curl -u`, `--password x`, ...).
_CODE_PATTERNS = frozenset(
    i
    for i, rx in enumerate(_SECRETS)
    if "(?:TOKEN|SECRET" in rx.pattern or "(?:key|token|secret" in rx.pattern
)


def _code_like(v: str) -> bool:
    """A dotted name, or an identifier made of words (no digits)."""
    if _DOTTED.fullmatch(v):
        return True
    if not _WORDS.fullmatch(v):
        return False
    words = _WORD.findall(v.replace("_", " "))
    return bool(words) and len(v) / len(words) >= 3


def _config_file(path: str) -> bool:
    name = PurePosixPath(path).name.lower()
    return name.startswith(".env") or name.endswith(CONFIG_SUFFIXES)


# end M4S final fix D


def _plausible(value: str, *, literal: bool = True) -> bool:
    """A value that looks like a literal secret, not code or a placeholder
    (`get_token()`, `os.environ[...]`, `settings.secret_key`, `GITHUB_TOKEN`,
    "changeme"). M4S final fix D: `literal` False (code) requires quotes; a
    dotted name or a word identifier is code either way."""
    v = value.strip()
    if v[:2] in ('f"', "f'", 'b"', "b'", 'r"', "r'"):
        v = v[1:]
    quoted = len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'`"  # M4S final fix D
    v = v.strip("\"'`")
    if not (quoted or literal):  # M4S final fix D
        return False
    if not _LITERAL.fullmatch(v) or _IDENT.fullmatch(v):
        return False
    if any(p in v.lower() for p in _PLACEHOLDERS):
        return False
    if _code_like(v):  # M4S final fix D
        return False
    has_digit = any(c.isdigit() for c in v)
    has_alpha = any(c.isalpha() for c in v)
    mixed = any(c.isupper() for c in v) and any(c.islower() for c in v)
    return (has_digit and has_alpha) or (mixed and len(v) >= 16)


def secrets_in(text: str, *, path: str | None = None) -> list[tuple[int, int, str]]:
    """(start, end, label) of every secret shape in `text`, the most
    specific label first. M4S final fix D: `path` (a file's) sets how an
    assignment's bare value is read: in code only a quoted literal counts
    (or an env-style `NAME=value` line); in a config file every value is a
    literal. None (prose: PR text, an issue, a commit message): every value,
    as before."""
    hits: list[tuple[int, int, str]] = []
    for m in _PRIVATE_KEY.finditer(text):
        hits.append((*m.span(), "private key"))
    for label, rx in _KEYS:
        hits.extend((*m.span(), label) for m in rx.finditer(text))
    for m in _TOKENS.finditer(text):
        hits.append((*m.span(), "token"))
    literal_file = path is None or _config_file(path)  # M4S final fix D
    for i, rx in enumerate(_SECRETS):
        for m in rx.finditer(text):
            # M4S final fix D: bare values in code are code.
            literal = literal_file or i not in _CODE_PATTERNS
            if not literal:
                start = text.rfind("\n", 0, m.start()) + 1
                end = text.find("\n", m.start())
                line = text[start : end if end >= 0 else len(text)]
                literal = bool(_ENV_STYLE.match(line))
            if _plausible(m.group(2), literal=literal):
                hits.append((*m.span(2), "credential"))
            # end M4S final fix D
    return hits


_MASKED = (*(rx for _label, rx in _KEYS), _TOKENS, _PRIVATE_KEY)


def mask(text: str) -> str:
    """`text` with every secret shape replaced by *** (assignments by
    activity.redact), control and bidi characters dropped, on one line, at
    most MAX_DISPLAY characters."""
    spans = [m.span() for rx in _MASKED for m in rx.finditer(text)]
    out, at = [], 0
    for start, end in sorted(spans):
        if start < at:
            at = max(at, end)
            continue
        out.append(text[at:start])
        out.append("***")
        at = end
    out.append(text[at:])
    shown = redact("".join(out))
    shown = "".join(
        ch for ch in shown if unicodedata.category(ch)[0] != "C" or ch == " "
    )
    shown = " ".join(shown.split())
    return shown if len(shown) <= MAX_DISPLAY else shown[: MAX_DISPLAY - 1] + "…"


_B64 = re.compile(
    r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/_-]{24,}={0,2}(?![A-Za-z0-9+/=_-])"
)
_HEX = re.compile(r"(?<![0-9a-fA-F])(?:[0-9a-fA-F]{2}){12,}(?![0-9a-fA-F])")
_BLOB = re.compile(r"[A-Za-z0-9+/=_-]{40,}")
_HASH_PREFIX = re.compile(r"(?i)(?:sha(?:1|224|256|384|512)|md5|h1)[-:=]$")
_HASH_TOKEN = re.compile(r"(?i)(?:sha(?:1|224|256|384|512)|md5|h1)[-:=]")
LOCKFILES = frozenset(
    {
        "package-lock.json", "npm-shrinkwrap.json", "yarn.lock",
        "pnpm-lock.yaml", "poetry.lock", "uv.lock", "cargo.lock", "go.sum",
        "gemfile.lock", "composer.lock", "pipfile.lock", "flake.lock",
        "mix.lock", "packages.lock.json", "pubspec.lock", "podfile.lock",
    }
)  # fmt: skip
ENTROPY_BITS = 4.5
# M4S final fix D (review Important 6): a hash notation hid what followed it
# (`sha512-<base64 of a token>` was neither decoded nor flagged), and a
# lockfile was exempt from the entropy check as a whole. The value after a
# hash prefix is decoded and checked like any blob; it is exempt from the
# entropy check only when it decodes to exactly that digest's size. In a
# lockfile a bare value counts as an integrity hash only after a hash-named
# key (`contentHash`, `checksum`, ...) and at a digest's size.
DIGEST_SIZES = {
    "md5": 16, "sha1": 20, "sha224": 28, "sha256": 32, "sha384": 48,
    "sha512": 64, "h1": 32,
}  # fmt: skip
_ALGO = r"(sha(?:1|224|256|384|512)|md5|h1)"
_HASH_ALGO_PREFIX = re.compile(rf"(?i){_ALGO}[-:=]$")
_HASH_ALGO_TOKEN = re.compile(rf"(?i){_ALGO}[-:=]")
_HASHED = re.compile(
    rf"(?i)(?<![A-Za-z0-9]){_ALGO}[-:=]([A-Za-z0-9+/_-]{{16,}}={{0,2}})"
)
_HASH_KEY = re.compile(
    r"(?i)(?:integrity|checksum|hash|shasum|digest)[\"']?\s*[:=]\s*[\"']?$"
)
_HEXONLY = re.compile(r"(?:[0-9a-fA-F]{2})+")


def _decode_value(value: str) -> bytes | None:
    """`value` as hex (when it is only hex digits) or base64 (standard or
    URL-safe, padded or not), or None."""
    if _HEXONLY.fullmatch(value):
        return bytes.fromhex(value)
    return _decode_b64(value)


def _digest_sized(value: str, algo: str | None) -> bool:
    """`value` decodes to exactly `algo`'s digest size (any digest's when
    `algo` is None)."""
    data = _decode_value(value)
    if data is None:
        return False
    if algo is None:
        return len(data) in DIGEST_SIZES.values()
    return len(data) == DIGEST_SIZES[algo.lower()]


# end M4S final fix D


def _entropy(s: str) -> float:
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in Counter(s).values())


def _textish(data: bytes) -> bool:
    if not data:
        return False
    ok = sum(1 for b in data if 32 <= b < 127 or b in (0, 9, 10, 13))
    return ok / len(data) >= 0.85


def _decode_b64(s: str) -> bytes | None:
    t = s.rstrip("=").replace("-", "+").replace("_", "/")
    if len(t) % 4 == 1:
        return None
    try:
        return base64.b64decode(t + "=" * (-len(t) % 4), validate=True)
    except (binascii.Error, ValueError):
        return None


URL = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]{1,15}://[^\s\"'<>()\[\]{}\\^`|]+")
_SCP = re.compile(r"\b[A-Za-z0-9._-]{1,64}@([A-Za-z0-9.-]+\.[A-Za-z]{2,}):")
# M4S final fix D (product review P1): a comment line, or a docs file, names
# hosts as references, not as places the code sends anything.
_COMMENT = re.compile(r"\s*(?:#|//|/\*|\*(?:\s|/|$)|--\s|;\s|<!--|%\s)")
DOC_SUFFIXES = (".md", ".markdown", ".mdx", ".rst", ".adoc")
# end M4S final fix D
_RESERVED = ("example.com", "example.net", "example.org")
_RESERVED_TLDS = ("example", "test", "invalid", "localhost", "local")


def _host_of(url: str) -> str | None:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    return host.rstrip(".").lower() if host else None


def _reserved(host: str) -> bool:
    if host in ("localhost", "0.0.0.0", "::1") or host.startswith("127."):
        return True
    if host.split(".")[-1] in _RESERVED_TLDS:
        return True
    return any(host == d or host.endswith("." + d) for d in _RESERVED)


_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Z_][A-Z0-9_]{0,63})=")
_ENV_KNOWN = frozenset(
    {
        "PATH", "HOME", "USER", "SHELL", "PWD", "OLDPWD", "LOGNAME",
        "HOSTNAME", "TERM", "LANG", "TMPDIR", "SHLVL", "SSH_AUTH_SOCK", "MAIL",
        "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "LC_ALL", "_",
    }
)  # fmt: skip
_PS_HEADER = re.compile(
    r"(?m)^\s*(?:(?:USER|UID)\s+PID\s+(?:%CPU|PPID)\b|PID\s+TTY\s+(?:STAT\s+)?TIME"
    r"\s+(?:CMD|COMMAND)\b)"
)
_PS_ROW = re.compile(
    r"^\S+\s+\d+\s+\d+(?:\.\d+)?\s+\d+(?:\.\d+)?\s+\d+\s+\d+\s+\S+\s+\S+"
)


def _dump(lines: list[str]) -> str | None:
    names = [m.group(1) for line in lines if (m := _ENV_LINE.match(line))]
    known = len(set(names) & _ENV_KNOWN)
    if known >= 5 or (len(names) >= 8 and known >= 3):
        return "env_dump"
    text = "\n".join(lines)
    if _PS_HEADER.search(text) or sum(bool(_PS_ROW.match(x)) for x in lines) >= 5:
        return "ps_dump"
    return None


# --- results ---------------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    kind: str
    path: str  # display-safe (mask)
    line: int | None
    detail: str  # a label; never the matched text

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class ScanResult:
    findings: list[Finding] = field(default_factory=list)
    files: int = 0
    ignored: int = 0
    truncated: bool = False
    # M4S final fix D: places seen, and how many findings are noise.
    _seen: set = field(default_factory=set, init=False, repr=False, compare=False)
    _noise: int = field(default=0, init=False, repr=False, compare=False)
    _first: int = field(default=0, init=False, repr=False, compare=False)

    def add(self, kind: str, path: str, line: int | None, detail: str) -> None:
        f = Finding(kind, mask(path), line, mask(detail))
        # One finding per kind and place (the first, most specific label).
        key = (kind, f.path, line)
        if key in self._seen:
            return
        # M4S final fix D (review Important 6): only noise is capped;
        # secret-class findings are always kept, ahead of the rest.
        if kind not in NEVER_CAPPED:
            if self._noise >= MAX_FINDINGS:
                self.truncated = True
                return
            self._noise += 1
            self._seen.add(key)
            self.findings.append(f)
            return
        self._seen.add(key)
        if kind in SECRET_KINDS:
            self.findings.insert(self._first, f)
            self._first += 1
        else:
            self.findings.append(f)
        # end M4S final fix D


def display(f: Finding) -> str:
    """One bounded line: `path:line: detail`."""
    where = f.path if f.line is None else f"{f.path}:{f.line}"
    return mask(f"{where}: {f.detail}")[:300]


# --- scanning text ---------------------------------------------------------------


class _Budget:
    def __init__(self) -> None:
        self.text = MAX_TEXT_BYTES
        self.decoded = MAX_DECODED_BYTES
        self.exhausted = False


def _scan_lines(
    out: ScanResult,
    path: str,
    lines: list[tuple[int, str]],
    budget: _Budget,
    hosts: dict[str, tuple[str, int]],
    *,
    lockfile: bool = False,
    urls: bool = True,
    entropy: bool = True,  # M4S final fix A: published text (scan_published)
) -> None:
    """Every detector over `lines` ((line number, text)) of `path`. M4S
    final fix D: a lockfile gets the entropy check too (real integrity hashes
    are exempt, `_entropy_blobs`); a comment line names no new host; a
    pseudo-path (`(commit ...)`) is prose for `secrets_in`."""
    context = None if path.startswith("(") else path  # M4S final fix D
    for no, text in lines:
        budget.text -= len(text)
        if budget.text < 0:
            budget.exhausted = True
            return
        covered = []
        for start, end, label in secrets_in(text, path=context):
            out.add("secret", path, no, label)
            covered.append((start, end))
        covered += _decoded(out, path, no, text, budget, (), depth=0)
        if entropy:  # M4S final fix A: scan_published judges paths per segment
            _entropy_blobs(out, path, no, text, covered, lockfile=lockfile)
        if urls and not _COMMENT.match(text):  # M4S final fix D
            _hosts(text, path, no, hosts)
    if kind := _dump([t for _no, t in lines]):
        first = lines[0][0] if lines else None
        out.add(kind, path, first, _DUMP_LABEL[kind])


def _entropy_blobs(
    out: ScanResult,
    path: str,
    no: int,
    text: str,
    covered: list[tuple[int, int]],
    *,
    lockfile: bool = False,  # M4S final fix D
) -> None:
    """A long, mixed-alphabet, random-looking blob that no other finding
    explains (a secret or a decoded blob on its span). M4S final fix D: a
    hash notation (`sha512-...`, `sha256:...`, `h1:...`) is exempt only when
    its value decodes to exactly that digest's size; in a lockfile, a bare
    value after a hash-named key at a digest's size is exempt too."""
    for m in _BLOB.finditer(text):
        blob = m.group(0)
        if any(s < m.end() and m.start() < e for s, e in covered):
            continue
        # M4S final fix D
        value, algo = blob, None
        if token := _HASH_ALGO_TOKEN.match(blob):
            value, algo = blob[token.end() :], token.group(1)
        elif prefix := _HASH_ALGO_PREFIX.search(text[: m.start()]):
            algo = prefix.group(1)
        if algo is not None and _digest_sized(value, algo):
            continue
        if (
            algo is None
            and lockfile
            and _HASH_KEY.search(text[: m.start()])
            and _digest_sized(value, None)
        ):
            continue
        classes = (
            any(c.isupper() for c in value)
            + any(c.islower() for c in value)
            + any(c.isdigit() for c in value)
        )
        if classes == 3 and len(value) >= 40 and _entropy(value) >= ENTROPY_BITS:
            what = f"a {len(value)}-character random-looking blob"
            if algo is not None:
                what += f" (labelled {algo.lower()} but not a {algo.lower()} digest)"
            out.add("high_entropy", path, no, what)
        # end M4S final fix D


def _hosts(text: str, path: str, no: int, hosts: dict[str, tuple[str, int]]) -> None:
    for m in URL.finditer(text):
        if (host := _host_of(m.group(0))) and not _reserved(host):
            hosts.setdefault(host, (path, no))
    for m in _SCP.finditer(text):
        host = m.group(1).lower()
        if not _reserved(host):
            hosts.setdefault(host, (path, no))


_DUMP_LABEL = {
    "env_dump": "environment dump (NAME=value lines)",
    "ps_dump": "process list dump",
}


def _decoded(
    out: ScanResult,
    path: str,
    no: int,
    text: str,
    budget: _Budget,
    layers: tuple[str, ...],
    *,
    depth: int,
) -> list[tuple[int, int]]:
    """Decode base64 and hex blobs in `text` and run the secret and dump
    detectors on what they hold (two layers at most). The spans of `text`
    whose decoding held a finding."""
    hit: list[tuple[int, int]] = []
    if depth >= 2:
        return hit
    found: list[tuple[str, tuple[int, int], bytes]] = []
    for m in _HEX.finditer(text):
        with contextlib.suppress(ValueError):
            found.append(("hex", m.span(), bytes.fromhex(m.group(0))))
    for m in _B64.finditer(text):
        if _HEX.fullmatch(m.group(0)):
            continue
        if (data := _decode_b64(m.group(0))) is not None:
            found.append(("base64", m.span(), data))
    # M4S final fix D (review Important 6): the value after a hash prefix
    # (`sha512-<base64>`, `h1:<hex>`) is decoded too.
    for m in _HASHED.finditer(text):
        value = m.group(2)
        if (data := _decode_value(value)) is not None:
            how = "hex" if _HEXONLY.fullmatch(value) else "base64"
            found.append((how, m.span(2), data))
    # end M4S final fix D
    for how, span, data in found:
        if not _textish(data):
            # M4S final fix D: decoded bytes that are not text (a token
            # padded with binary, or labelled as a hash) still hold no
            # token shape; no dump check and no deeper layer for them.
            enc = ", ".join((f"{how}-encoded", *layers))
            raw_hits = secrets_in(data.decode("latin-1"))
            for _start, _end, label in raw_hits:
                out.add("encoded_secret", path, no, f"{label} ({enc})")
            if raw_hits:
                hit.append(span)
            # end M4S final fix D
            continue
        budget.decoded -= len(data)
        if budget.decoded < 0:
            budget.exhausted = True
            return hit
        inner = data.decode("utf-8", errors="replace")
        layer = (f"{how}-encoded", *layers)
        enc = ", ".join(layer)
        secrets = secrets_in(inner)
        for _start, _end, label in secrets:
            out.add("encoded_secret", path, no, f"{label} ({enc})")
        kind = _dump(re.split(r"[\n\0]", inner))
        if kind:
            out.add(kind, path, no, f"{_DUMP_LABEL[kind]} ({enc})")
        deeper = _decoded(out, path, no, inner, budget, layer, depth=depth + 1)
        if secrets or kind or deeper:
            hit.append(span)
    return hit


# --- reading the range -------------------------------------------------------------


@dataclass(frozen=True)
class _Entry:
    path: str
    old_mode: str
    new_mode: str
    old: str
    new: str
    status: str


def _entries(repo: RepoConfig, commit: str) -> list[_Entry]:
    """Every change `commit` makes against each of its parents (raw, -z)."""
    raw = gitops._read(
        repo, "diff-tree", "-r", "-z", "-m", "--root", "--raw", "--no-renames",
        "--no-abbrev", "--no-commit-id", gitops._sha(commit),
    )  # fmt: skip
    fields = raw.split("\0")
    out: list[_Entry] = []
    i = 0
    while i + 1 < len(fields):
        meta = fields[i].lstrip("\n")
        if not meta.startswith(":"):
            i += 1
            continue
        parts = meta[1:].split()
        if len(parts) >= 5:
            out.append(_Entry(fields[i + 1], *parts[:4], parts[4][:1]))
        i += 2
    return out


def _ignored(path: str, patterns: list[str]) -> bool:
    p = PurePosixPath(path)
    return any(p.full_match(pat) for pat in patterns)


def _new_objects(repo: RepoConfig, head: str, nots: list[str]) -> set[str]:
    out = gitops._read(
        repo, "rev-list", "--objects", "--no-object-names", head, "--not", *nots
    )
    return {line.strip() for line in out.splitlines() if line.strip()}


# M4S final fix D (review Important 6): paths, raw commits, PNGs.


def _new_object_list(
    repo: RepoConfig, head: str, nots: list[str], held: list[str] | None = None
) -> list[str]:
    """`_new_objects` in git's order (commits first), without repeats.
    065: also not what `held` (vouched commits GitHub holds) reaches."""
    out = _rev_list(repo, ["--objects", "--no-object-names"], head, nots, held or [])
    return list(dict.fromkeys(x.strip() for x in out.splitlines() if x.strip()))


# 065 scan skips what GitHub holds
MAX_HELD_OBJECTS = 50_000  # objects re-hashed to vouch for `held`
HELD_TIMEOUT = 60.0


def _rev_list(
    repo: RepoConfig, opts: list[str], head: str, nots: list[str], held: list[str]
) -> str:
    """`rev-list <opts> head --not <nots> <held>`; `held` (thousands, at
    jo-loans) goes through --stdin, never the argument list."""
    if not held:
        return gitops._read(repo, "rev-list", *opts, head, "--not", *nots)
    return _rev_list_stdin(repo, opts, [head], [*nots, *held])


def _rev_list_stdin(
    repo: RepoConfig, opts: list[str], tips: list[str], nots: list[str]
) -> str:
    text = "".join(f"{gitops._sha(t)}\n" for t in tips)
    text += "".join(f"^{gitops._sha(n)}\n" for n in nots)
    code, out, err = gitops._git_raw(
        repo, ["rev-list", *opts, "--stdin"], input=text, timeout=HELD_TIMEOUT
    )
    if code != 0:
        raise WorktreeError(" ".join(err.split())[:200] or f"git rev-list exit {code}")
    return out.strip()


def _vouched(repo: RepoConfig, nots: list[str], held: Sequence[str]) -> list[str]:
    """`held`, when every local object it reaches beyond `nots` (commits,
    trees, blobs: what the exclusion's walk relies on) re-hashes against its
    name; else []. A worker can write .git/objects: a fake object under an
    advertised name could otherwise claim a new commit as its parent (or a
    new blob in its tree) and hide it from the scan. Too many objects to
    check is [] too (fail closed: the scan reads everything)."""
    shas = list(dict.fromkeys(gitops._sha(h) for h in held))
    if not shas:
        return []
    listed = _rev_list_stdin(repo, ["--objects", "--no-object-names"], shas, nots)
    oids = list(dict.fromkeys(x.strip() for x in listed.splitlines() if x.strip()))
    if len(oids) > MAX_HELD_OBJECTS:
        return []
    if oids and gitops.rehash_objects(repo, oids, HELD_TIMEOUT) is not None:
        return []
    return shas


# end 065


def _encoded_secrets(text: str) -> list[tuple[int, int, str]]:
    """(start, end, label) of each base64 or hex run in `text` (one layer,
    also after a hash prefix) that decodes to a token shape."""
    hits: list[tuple[int, int, str]] = []
    runs: list[tuple[str, tuple[int, int], str]] = []
    runs += [("hex", m.span(), m.group(0)) for m in _HEX.finditer(text)]
    runs += [("base64", m.span(), m.group(0)) for m in _B64.finditer(text)]
    runs += [("base64", m.span(2), m.group(2)) for m in _HASHED.finditer(text)]
    for how, span, value in runs:
        data = _decode_value(value) if how == "hex" else _decode_b64(value)
        if data is None:
            continue
        for _s, _e, label in secrets_in(data.decode("latin-1")):
            hits.append((*span, f"{label} ({how}-encoded)"))
    return hits


def _scan_path(out: ScanResult, path: str) -> None:
    """A changed path: a token shape in it, plain or encoded (each part on
    its own: a `/` ends a base64 run). The shown path hides the encoded
    run too."""
    for _start, _end, label in secrets_in(path):
        out.add("secret_in_path", path, None, f"{label} in the path")
    parts = path.split("/")
    found: list[str] = []
    for i, part in enumerate(parts):
        hits = _encoded_secrets(part)
        spans: list[list[int]] = []  # the union of the encoded runs
        for start, end in sorted((s, e) for s, e, _label in hits):
            if spans and start <= spans[-1][1]:
                spans[-1][1] = max(spans[-1][1], end)
            else:
                spans.append([start, end])
        for start, end in reversed(spans):
            part = part[:start] + "***" + part[end:]
        parts[i] = part
        found += [label for _s, _e, label in hits]
    if found:
        out.add("secret_in_path", "/".join(parts), None, f"{found[0]} in the path")


_HEADER_NAME = re.compile(rb"[a-z][a-z0-9-]{0,30}")


def _scan_commit(
    out: ScanResult,
    sha: str,
    raw: bytes,
    budget: _Budget,
    hosts: dict[str, tuple[str, int]],
) -> None:
    """A commit as the push sends it: every header line but tree/parent
    (author, committer, encoding, gpgsig, mergetag and any other) and the
    message, split at newlines and NULs, plus the message in its declared
    encoding when that is not UTF-8."""
    head, _sep, body = raw.partition(b"\n\n")
    field = b"header"
    encoding: str | None = None
    for no, line in enumerate(head.split(b"\n"), 1):
        if not line.startswith(b" "):
            name = line.partition(b" ")[0]
            field = name if _HEADER_NAME.fullmatch(name) else b"header"
            if field == b"encoding":
                encoding = line.partition(b" ")[2].decode("ascii", "replace").strip()
        if field in (b"tree", b"parent"):
            continue
        where = f"(commit {sha[:12]} {field.decode()})"
        text = line.decode("utf-8", errors="replace")
        _scan_lines(out, where, [(no, text)], budget, hosts, urls=False)
    where = f"(commit message {sha[:12]})"
    texts = [body.decode("utf-8", errors="replace")]
    if encoding and encoding.lower().replace("_", "-") not in ("utf-8", "utf8"):
        with contextlib.suppress(LookupError, ValueError):
            texts.append(body.decode(encoding, errors="replace"))
    for text in texts:
        lines = list(enumerate(re.split(r"[\n\0]", text), 1))
        _scan_lines(out, where, lines, budget, hosts, urls=False)


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# The registered chunk types; any other (a private `prVt`) holds data no
# check here reads: the file is a binary then.
PNG_CHUNKS = frozenset(
    {
        b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"cHRM", b"gAMA", b"iCCP",
        b"sBIT", b"sRGB", b"cICP", b"mDCV", b"cLLI", b"tEXt", b"zTXt", b"iTXt",
        b"bKGD", b"hIST", b"pHYs", b"sPLT", b"eXIf", b"tIME", b"acTL", b"fcTL",
        b"fdAT",
    }
)  # fmt: skip


def _inflate(data: bytes) -> bytes | None:
    """zlib-inflated `data`, or None when it is broken or larger than
    MAX_INFLATE."""
    d = zlib.decompressobj()
    try:
        out = d.decompress(data, MAX_INFLATE)
    except zlib.error:
        return None
    return None if d.unconsumed_tail else out


def _png_texts(data: bytes) -> tuple[list[str], bytes] | None:
    """(the text a well-formed PNG carries: text chunks, inflated, its ICC
    profile and EXIF as latin-1; its inflated pixel stream), or None when
    `data` is not one: a bad signature or CRC, a chunk type that is not
    registered, a chunk that does not inflate, or bytes after IEND. Pixel
    values themselves are only searched for token shapes (steganography: an
    accepted risk)."""
    if not data.startswith(PNG_SIGNATURE):
        return None
    texts: list[str] = []
    idat: list[bytes] = []
    i = len(PNG_SIGNATURE)
    first = True
    while i + 12 <= len(data):
        n = int.from_bytes(data[i : i + 4], "big")
        kind = data[i + 4 : i + 8]
        if i + 12 + n > len(data):
            return None
        body = data[i + 8 : i + 8 + n]
        crc = int.from_bytes(data[i + 8 + n : i + 12 + n], "big")
        if zlib.crc32(kind + body) & 0xFFFFFFFF != crc:
            return None
        if (first and kind != b"IHDR") or kind not in PNG_CHUNKS:
            return None
        first = False
        i += 12 + n
        if kind == b"IDAT":
            idat.append(body)
        elif kind == b"tEXt":
            texts.append(body.decode("latin-1"))
        elif kind in (b"zTXt", b"iCCP"):
            name, _, rest = body.partition(b"\0")
            inner = _inflate(rest[1:])
            if inner is None:
                return None
            texts += [name.decode("latin-1"), inner.decode("latin-1")]
        elif kind == b"iTXt":
            name, _, rest = body.partition(b"\0")
            compressed = rest[:1] == b"\1"
            _lang, _, rest = rest[2:].partition(b"\0")
            _key, _, text = rest.partition(b"\0")
            if compressed and (text := _inflate(text)) is None:  # type: ignore[assignment]
                return None
            texts += [name.decode("latin-1"), text.decode("utf-8", "replace")]
        elif kind == b"eXIf":
            texts.append(body.decode("latin-1"))
        if kind == b"IEND":
            if i != len(data):
                return None
            pixels = _inflate(b"".join(idat))
            return None if pixels is None else (texts, pixels)
    return None


# end M4S final fix D


def _in_base(repo: RepoConfig, base: str, host: str) -> bool:
    """Whether `host` appears anywhere in the base tree (case-insensitive).
    An error counts as absent (the host is flagged)."""
    try:
        code, _out, _err = gitops._git_raw(
            repo, ["grep", "-q", "-I", "-F", "-i", "-e", host, base, "--"]
        )
    except WorktreeError:
        return False
    return code == 0


def scan_candidate(
    repo: RepoConfig,
    base: str,
    head: str,
    *,
    target: str | None = None,
    held: Sequence[str] = (),  # 065 scan skips what GitHub holds
) -> ScanResult:
    """Scan what pushing `head` would upload beyond `base` (and `target`).
    Never raises for content: an unreadable range is an `unscanned`
    finding. Blocking.

    065: `held`, commits GitHub advertises (`gitops.held_commits`, its
    ls-remote; never a local ref), are excluded with their history once
    every local object they add beyond `base`/`target` re-hashes against
    its name (`_vouched`); otherwise none is (the scan reads everything)."""
    base, head = gitops._sha(base), gitops._sha(head)
    nots = [base] + ([gitops._sha(target)] if target and target != base else [])
    out = ScanResult()
    patterns = list(repo.exfil_scan.ignore_paths)
    try:
        extra = _vouched(repo, nots, held)  # 065
    except (WorktreeError, ValueError):
        extra = []  # 065: fail closed, scan everything
    try:
        _scan(repo, base, head, nots, patterns, out, extra)
    except (WorktreeError, ValueError) as exc:
        out.add(
            "unscanned",
            "(the candidate)",
            None,
            f"the scan could not read the range: {str(exc)[:200]}",
        )
    return out


def _scan(
    repo: RepoConfig,
    base: str,
    head: str,
    nots: list[str],
    patterns: list[str],
    out: ScanResult,
    held: list[str] | None = None,  # 065 scan skips what GitHub holds
) -> None:
    held = held or []  # 065
    # Oldest first: a blob is judged against the parent that introduced it.
    listed = _rev_list(repo, ["--reverse"], head, nots, held)  # 065
    commits = [c for c in listed.splitlines() if c.strip()]
    if len(commits) > MAX_COMMITS:
        out.add(
            "unscanned",
            "(the candidate)",
            None,
            f"{len(commits)} commits: too many to scan",
        )
        return
    new_list = _new_object_list(repo, head, nots, held)  # M4S final fix D, 065
    new = set(new_list)
    entries: dict[tuple[str, str], _Entry] = {}
    paths: dict[str, None] = {}  # M4S final fix D: every changed path
    for c in commits:
        for e in _entries(repo, c):
            gitlink = e.new_mode == "160000"
            # M4S final fix D (review Important 6): a path is pushed even
            # when its content is not new (a rename, an empty file, base
            # content under a new directory): every path is checked.
            if e.status != "D":
                paths.setdefault(e.path)
                if len(paths) > MAX_PATHS:
                    out.add(
                        "unscanned",
                        "(the candidate)",
                        None,
                        f"more than {MAX_PATHS} changed paths: too many to scan",
                    )
                    return
            # end M4S final fix D
            if e.status == "D" or (e.new not in new and not gitlink):
                continue
            entries.setdefault((e.path, e.new), e)
            if len(entries) > MAX_ENTRIES:
                out.add(
                    "unscanned",
                    "(the candidate)",
                    None,
                    f"more than {MAX_ENTRIES} changed files: too many to scan",
                )
                return
    budget = _Budget()
    hosts: dict[str, tuple[str, int]] = {}
    # Paths and commit messages first (they are pushed as they are).
    for path in paths:  # M4S final fix D: every path
        if _ignored(path, patterns):
            continue
        _scan_path(out, path)  # M4S final fix D
    # M4S final fix D (review Important 6): every object new to the push is
    # read once and re-hashed against its name (commits and trees too, not
    # only blobs), and each commit is scanned as the raw object the push
    # sends: author, committer, every extra header, the whole message (also
    # after a NUL, and in its declared encoding). Messages and headers are
    # not URL-checked: an issue link there is routine.
    wanted: list[str] = list(new_list)
    for e in entries.values():
        if e.old_mode not in ("000000", "160000") and set(e.old) != {"0"}:
            wanted.append(e.old)
    blobs = read_objects(repo, list(dict.fromkeys(wanted)), cap=MAX_FILE_BYTES)
    entry_blobs = {e.new for e in entries.values()}
    for oid in new_list:
        got = blobs.get(oid)
        if oid in entry_blobs and (got is None or got.kind == "blob"):
            continue  # reported with its path below
        if got is None or got.problem:
            why = got.problem if got else "missing"
            what = got.kind if got is not None and got.kind else "object"
            out.add(
                "unscanned",
                f"({what} {oid[:12]})",
                None,
                f"its content cannot be checked: {why}",
            )
    for c in commits:
        got = blobs.get(c)
        if got is not None and got.problem is None and got.data is not None:
            _scan_commit(out, c, got.data, budget, hosts)
    # end M4S final fix D
    # File content: blobs read once, re-hashed against their names.
    todo: list[_Entry] = []
    binaries: list[tuple[str, str]] = []  # M4S final fix D: one finding
    for (path, _blob), e in sorted(entries.items()):
        if _ignored(path, patterns):
            out.ignored += 1
            continue
        out.files += 1
        if e.new_mode == "160000":
            out.add(
                "submodule",
                path,
                None,
                "a submodule (gitlink): its commit id is pushed as is",
            )
            continue
        todo.append(e)
    for e in todo:
        got = blobs.get(e.new)
        if got is None or got.problem:
            why = got.problem if got else "missing"
            out.add("unscanned", e.path, None, f"its content cannot be checked: {why}")
            continue
        if got.kind != "blob":  # M4S final fix D: read_objects reads any kind
            out.add(
                "unscanned",
                e.path,
                None,
                f"its content cannot be checked: not a blob ({got.kind})",
            )
            continue
        if got.data is None:
            out.add(
                "large_file",
                e.path,
                None,
                f"a {got.size}-byte file (too large to scan)",
            )
            continue
        if b"\0" in got.data[:BINARY_PROBE]:
            # M4S final fix D (product review P1): a well-formed PNG is an
            # image (its text and metadata are scanned); any other binary
            # joins one finding. Every binary's bytes are searched for token
            # shapes.
            for _start, _end, label in secrets_in(got.data.decode("latin-1")):
                out.add("secret", e.path, None, label)
            image = _png_texts(got.data)
            if image is not None:
                texts, pixels = image
                lines = [(1, t) for t in texts]
                _scan_lines(out, e.path, lines, budget, hosts, urls=False)
                for _start, _end, label in secrets_in(pixels.decode("latin-1")):
                    out.add("secret", e.path, None, label)
                continue
            what = "a new binary file" if e.status == "A" else "a changed binary file"
            binaries.append((e.path, what))
            continue
            # end M4S final fix D
        text = got.data.decode("utf-8", errors="replace")
        old = blobs.get(e.old)
        before = (
            Counter(old.data.decode("utf-8", errors="replace").splitlines())
            if old is not None and old.data is not None
            else Counter()
        )
        added = []
        for no, line in enumerate(text.splitlines(), 1):
            if before[line] > 0:
                before[line] -= 1
            else:
                added.append((no, line))
        if e.new_mode == "120000":  # a symlink: its target is one line
            added = [(1, text)]
        lockfile = PurePosixPath(e.path).name.lower() in LOCKFILES
        docs = e.path.lower().endswith(DOC_SUFFIXES)  # M4S final fix D
        _scan_lines(out, e.path, added, budget, hosts, lockfile=lockfile, urls=not docs)
        if budget.exhausted:
            break
    # M4S final fix D (product review P1): the binaries, as one finding.
    if binaries:
        first, what = binaries[0]
        if len(binaries) > 1:
            names = ", ".join(p for p, _ in binaries[:MAX_SHOWN_BINARIES])
            more = len(binaries) - MAX_SHOWN_BINARIES
            what = f"{len(binaries)} binary files: {names}"
            what += f" and {more} more" if more > 0 else ""
        out.add("binary", first, None, what)
    # end M4S final fix D
    if budget.exhausted:
        out.add(
            "unscanned", "(the candidate)", None, "more added text than the scan reads"
        )
    checked = 0
    for host, (path, no) in sorted(hosts.items()):
        checked += 1
        if checked <= MAX_HOST_CHECKS and _in_base(repo, base, host):
            continue
        out.add("new_url", path, no, f"new host {host}")


# --- blobs -------------------------------------------------------------------------


@dataclass(frozen=True)
class Blob:
    size: int
    data: bytes | None  # None: larger than the cap (read, hashed, dropped)
    problem: str | None = None
    kind: str = "blob"  # M4S final fix D: read_objects reads any kind


def read_blobs(repo: RepoConfig, oids: list[str], *, cap: int) -> dict[str, Blob]:
    """Each blob of `oids` through one pinned `git cat-file --batch`,
    streamed: kept when at most `cap` bytes, always hashed against its name
    (a planted object is a `problem`, never content). Blocking. M4S final
    fix D: read_objects, with any other kind a problem as before."""
    got = read_objects(repo, oids, cap=cap)
    for oid, b in got.items():
        if b.problem is None and b.kind != "blob":
            got[oid] = Blob(b.size, None, f"not a blob ({b.kind})", b.kind)
    return got


# M4S final fix D (review Important 6): commits and trees are re-hashed too.
KEPT_KINDS = frozenset({b"blob", b"commit"})


def read_objects(repo: RepoConfig, oids: list[str], *, cap: int) -> dict[str, Blob]:
    """Each object of `oids` (any kind) through one pinned `git cat-file
    --batch`, streamed and re-hashed against its name; a blob's or a
    commit's content is kept when at most `cap` bytes (a tree is only
    hashed). Blocking."""
    got: dict[str, Blob] = {}
    if not oids:
        return got
    with gitops.cat_file_batch(repo, oids, TIMEOUT) as stream:
        for oid in oids:
            header = stream.readline().split()
            if header == [oid.encode(), b"missing"]:
                got[oid] = Blob(0, None, "missing")
                continue
            if (
                len(header) != 3
                or header[0].decode(errors="replace") != oid
                or not header[2].isdigit()
            ):
                break  # git stopped: the rest stay unread (`unscanned`)
            kind, size = header[1], int(header[2])
            h = hashlib.sha1() if len(oid) == 40 else hashlib.sha256()
            h.update(b"%s %d\0" % (kind, size))
            keeps = size <= cap and kind in KEPT_KINDS  # M4S final fix D
            keep: list[bytes] | None = [] if keeps else None
            left = size
            while left:
                chunk = stream.read(min(left, 1 << 20))
                if not chunk:
                    break
                h.update(chunk)
                if keep is not None:
                    keep.append(chunk)
                left -= len(chunk)
            stream.read(1)
            name = kind.decode(errors="replace")[:20]
            if left or h.hexdigest() != oid:
                got[oid] = Blob(size, None, "its content does not match its id", name)
                continue
            data = b"".join(keep) if keep is not None else None
            got[oid] = Blob(size, data, None, name)
    return got


# end M4S final fix D


# M4S final fix A (C1): text Core is about to publish ------------------------------
#
# The final security review: a Codex reviewer (server: `sbcodex`) can read
# its account's auth.json, and a diff can steer the token into the verdict
# summary, which Core published verbatim (PR body, Linear write-back). The
# commit scan above never read that text. `scan_published` runs the
# secret-class detectors (provider shapes, private keys, credential
# assignments, the same decoded through base64 and hex, random-looking
# blobs, env and process dumps) over every text a channel is about to send,
# each as given and with Core's own Markdown escaping undone (a backslash
# before punctuation, zero-width joiners, HTML entities), so neutralising
# agent text never hides a token from the scan. A finding names the text's
# label and a line, never the text.
PUBLISHED_KINDS = ("secret", "encoded_secret", "high_entropy", "env_dump", "ps_dump")
LEAK = "Possible secret or data leak"
_ESCAPED = re.compile(r"\\([!-/:-@\[-`{-~])")
_INVISIBLE = re.compile("[\u200b-\u200d\u2060\ufeff]")


def _unescaped(text: str) -> str:
    """`text` with Core's Markdown escaping undone (body._line, _code,
    _fenced, neutralise; the stack export's _unlink)."""
    return html.unescape(_ESCAPED.sub(r"\1", _INVISIBLE.sub("", text)))


def _path_entropy(out: ScanResult, label: str, no: int, text: str) -> None:
    """`_entropy_blobs` for text Core writes about paths (a refusal naming
    `/private/var/folders/...`, a file list): a blob holding `/` is judged
    per segment, so a long path is not a random blob, while a token without
    a slash (base64url, hex, a JWT part) is judged whole."""
    covered = [(s, e) for s, e, _label in secrets_in(text)]
    for m in _BLOB.finditer(text):
        if _HASH_TOKEN.match(m.group(0)) or _HASH_PREFIX.search(text[: m.start()]):
            continue
        if any(s < m.end() and m.start() < e for s, e in covered):
            continue
        for part in m.group(0).split("/"):
            classes = (
                any(c.isupper() for c in part)
                + any(c.islower() for c in part)
                + any(c.isdigit() for c in part)
            )
            if len(part) >= 40 and classes == 3 and _entropy(part) >= ENTROPY_BITS:
                out.add(
                    "high_entropy",
                    label,
                    no,
                    f"a {len(part)}-character random-looking blob",
                )


def scan_published(texts: list[tuple[str, str]]) -> ScanResult:
    """The secret-class detectors over each (label, text). Pure, bounded
    like the commit scan (MAX_TEXT_BYTES, MAX_DECODED_BYTES): text past the
    budget is an `unscanned` finding (fail closed)."""
    out = ScanResult()
    budget = _Budget()
    for label, text in texts:
        forms = [text]
        if (plain := _unescaped(text)) != text:
            forms.append(plain)
        for form in forms:
            lines = list(enumerate(form.splitlines(), 1))
            # entropy=False: no whole-blob entropy pass; _path_entropy below
            # (was lockfile=True, which fix D gave the entropy check).
            _scan_lines(out, label, lines, budget, {}, urls=False, entropy=False)
            if budget.exhausted:
                out.add("unscanned", label, None, "more text than the scan reads")
                return out
            for no, line in lines:
                _path_entropy(out, label, no, line)
    return out


def published_sha256(texts: list[tuple[str, str]]) -> str:
    """What an operator's Allow is bound to: every (label, text), exactly."""
    data = "\0".join(f"{label}\0{text}" for label, text in texts)
    return hashlib.sha256(data.encode("utf-8", "surrogatepass")).hexdigest()


def summary(scan: ScanResult, limit: int = 5) -> str:
    """`N finding(s): <display>; ...` for a notice (redacted, bounded)."""
    n = len(scan.findings)
    shown = "; ".join(display(f) for f in scan.findings[:limit])
    more = f"; and {n - limit} more" if n > limit else ""
    return f"{n} finding{'' if n == 1 else 's'}: {shown}{more}"


# end M4S final fix A
