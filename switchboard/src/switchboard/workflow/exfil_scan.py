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
target`): a merge of the target brings nothing to flag. Of a changed text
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
from collections import Counter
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


def _plausible(value: str) -> bool:
    """A value that looks like a literal secret, not code or a placeholder
    (`get_token()`, `os.environ[...]`, `settings.secret_key`, `GITHUB_TOKEN`,
    "changeme")."""
    v = value.strip()
    if v[:2] in ('f"', "f'", 'b"', "b'", 'r"', "r'"):
        v = v[1:]
    v = v.strip("\"'`")
    if not _LITERAL.fullmatch(v) or _IDENT.fullmatch(v):
        return False
    if any(p in v.lower() for p in _PLACEHOLDERS):
        return False
    has_digit = any(c.isdigit() for c in v)
    has_alpha = any(c.isalpha() for c in v)
    mixed = any(c.isupper() for c in v) and any(c.islower() for c in v)
    return (has_digit and has_alpha) or (mixed and len(v) >= 16)


def secrets_in(text: str) -> list[tuple[int, int, str]]:
    """(start, end, label) of every secret shape in `text`, the most
    specific label first."""
    hits: list[tuple[int, int, str]] = []
    for m in _PRIVATE_KEY.finditer(text):
        hits.append((*m.span(), "private key"))
    for label, rx in _KEYS:
        hits.extend((*m.span(), label) for m in rx.finditer(text))
    for m in _TOKENS.finditer(text):
        hits.append((*m.span(), "token"))
    for rx in _SECRETS:
        for m in rx.finditer(text):
            if _plausible(m.group(2)):
                hits.append((*m.span(2), "credential"))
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

    def add(self, kind: str, path: str, line: int | None, detail: str) -> None:
        f = Finding(kind, mask(path), line, mask(detail))
        # One finding per kind and place (the first, most specific label).
        if any((g.kind, g.path, g.line) == (kind, f.path, line) for g in self.findings):
            return
        if len(self.findings) >= MAX_FINDINGS:
            self.truncated = True
            return
        self.findings.append(f)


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
) -> None:
    """Every detector over `lines` ((line number, text)) of `path`."""
    for no, text in lines:
        budget.text -= len(text)
        if budget.text < 0:
            budget.exhausted = True
            return
        covered = []
        for start, end, label in secrets_in(text):
            out.add("secret", path, no, label)
            covered.append((start, end))
        covered += _decoded(out, path, no, text, budget, (), depth=0)
        if not lockfile:
            _entropy_blobs(out, path, no, text, covered)
        if urls:
            _hosts(text, path, no, hosts)
    if kind := _dump([t for _no, t in lines]):
        first = lines[0][0] if lines else None
        out.add(kind, path, first, _DUMP_LABEL[kind])


def _entropy_blobs(
    out: ScanResult, path: str, no: int, text: str, covered: list[tuple[int, int]]
) -> None:
    """A long, mixed-alphabet, random-looking blob that no other finding
    explains (a secret or a decoded blob on its span); hash notations
    (`sha512-...`, `sha256:...`, `h1:...`) are not blobs."""
    for m in _BLOB.finditer(text):
        blob = m.group(0)
        if _HASH_TOKEN.match(blob) or _HASH_PREFIX.search(text[: m.start()]):
            continue
        if any(s < m.end() and m.start() < e for s, e in covered):
            continue
        classes = (
            any(c.isupper() for c in blob)
            + any(c.islower() for c in blob)
            + any(c.isdigit() for c in blob)
        )
        if classes == 3 and _entropy(blob) >= ENTROPY_BITS:
            out.add(
                "high_entropy", path, no, f"a {len(blob)}-character random-looking blob"
            )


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
    for how, span, data in found:
        if not _textish(data):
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
    repo: RepoConfig, base: str, head: str, *, target: str | None = None
) -> ScanResult:
    """Scan what pushing `head` would upload beyond `base` (and `target`).
    Never raises for content: an unreadable range is an `unscanned`
    finding. Blocking."""
    base, head = gitops._sha(base), gitops._sha(head)
    nots = [base] + ([gitops._sha(target)] if target and target != base else [])
    out = ScanResult()
    patterns = list(repo.exfil_scan.ignore_paths)
    try:
        _scan(repo, base, head, nots, patterns, out)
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
) -> None:
    # Oldest first: a blob is judged against the parent that introduced it.
    listed = gitops._read(repo, "rev-list", "--reverse", head, "--not", *nots)
    commits = [c for c in listed.splitlines() if c.strip()]
    if len(commits) > MAX_COMMITS:
        out.add(
            "unscanned",
            "(the candidate)",
            None,
            f"{len(commits)} commits: too many to scan",
        )
        return
    new = _new_objects(repo, head, nots)
    entries: dict[tuple[str, str], _Entry] = {}
    for c in commits:
        for e in _entries(repo, c):
            gitlink = e.new_mode == "160000"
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
    for path, _blob in entries:
        if _ignored(path, patterns):
            continue
        for _start, _end, label in secrets_in(path):
            out.add("secret_in_path", path, None, f"{label} in the path")
    # Messages are not URL-checked: an issue link there is routine.
    log = gitops._read(repo, "log", "--format=%H%n%B%x00", head, "--not", *nots)
    for record in log.split("\0"):
        sha, _, msg = record.strip("\n").partition("\n")
        if gitops.HEX40.fullmatch(sha):
            lines = list(enumerate(msg.splitlines(), 1))
            where = f"(commit message {sha[:12]})"
            _scan_lines(out, where, lines, budget, hosts, urls=False)
    # File content: blobs read once, re-hashed against their names.
    wanted: list[str] = []
    todo: list[_Entry] = []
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
        wanted.append(e.new)
        if e.old_mode not in ("000000", "160000") and set(e.old) != {"0"}:
            wanted.append(e.old)
    blobs = read_blobs(repo, list(dict.fromkeys(wanted)), cap=MAX_FILE_BYTES)
    for e in todo:
        got = blobs.get(e.new)
        if got is None or got.problem:
            why = got.problem if got else "missing"
            out.add("unscanned", e.path, None, f"its content cannot be checked: {why}")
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
            what = "a new binary file" if e.status == "A" else "a changed binary file"
            out.add("binary", e.path, None, what)
            continue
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
        _scan_lines(out, e.path, added, budget, hosts, lockfile=lockfile)
        if budget.exhausted:
            break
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


def read_blobs(repo: RepoConfig, oids: list[str], *, cap: int) -> dict[str, Blob]:
    """Each blob of `oids` through one pinned `git cat-file --batch`,
    streamed: kept when at most `cap` bytes, always hashed against its name
    (a planted object is a `problem`, never content). Blocking."""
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
            keep: list[bytes] | None = [] if size <= cap else None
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
            if left or h.hexdigest() != oid:
                got[oid] = Blob(size, None, "its content does not match its id")
                continue
            if kind != b"blob":
                got[oid] = Blob(size, None, f"not a blob ({kind.decode()})")
                continue
            got[oid] = Blob(size, b"".join(keep) if keep is not None else None)
    return got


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
            # lockfile=True: no whole-blob entropy pass; _path_entropy below.
            _scan_lines(out, label, lines, budget, {}, lockfile=True, urls=False)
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
