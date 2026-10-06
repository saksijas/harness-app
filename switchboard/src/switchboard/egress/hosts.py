"""M4S Task 4: the one hostname validator (E3), the model and upload-capable
host lists (S10, S11) and the blocked address ranges (spec §5.3).

Every egress allowlist goes through `validate_hosts`: per-repo
`egress.hosts`, `egress.model_hosts`, `sandbox.network_allowed_domains`,
`egress render` and the proxy. Exact hostnames only: no wildcard, no IP, no
port, no scheme. `deploy/egress-setup` mirrors `HOST_PATTERN` in bash (it
must not import this package); a test pins the two equal (Task 10).
"""

import ipaddress
import re
import socket

# One DNS label (1-63, letters/digits/hyphens, no hyphen at either end),
# then one or more further labels: the chain both Python and bash apply.
HOST_PATTERN = (
    r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+"
)
# Python adds the 253-character bound (bash checks the length separately).
# Use `fullmatch`: `$` alone would accept a trailing newline.
HOST_RE = re.compile(r"^(?=.{1,253}$)" + HOST_PATTERN + r"$")
# A last label a URL parser or resolver may read as an IPv4 number
# (`example.123`, `a.0x7f`, `1.2.3.4.5`): refused, never a real TLD.
_NUMERIC_LABEL = re.compile(r"(0x[0-9a-f]*|[0-9]+)")

# S10: fixed per runtime; `egress.model_hosts` overrides per server. Live
# checklist item L2 confirms the exact names.
DEFAULT_MODEL_HOSTS: dict[str, tuple[str, ...]] = {
    "claude": ("api.anthropic.com", "console.anthropic.com", "claude.ai"),
    "codex": ("chatgpt.com", "auth.openai.com", "api.openai.com"),
}
# S11: hosts that accept uploads; doctor names any a repo allows (Task 14).
UPLOAD_CAPABLE = frozenset(
    {
        "github.com",
        "api.github.com",
        "uploads.github.com",
        "gitlab.com",
        "registry.npmjs.org",
        "upload.pypi.org",
        "bitbucket.org",
    }
)
# Never dialled by the proxy whatever a name resolves to: this-host,
# private, tailnet (100.64/10), loopback, link-local (cloud metadata),
# multicast, reserved, IPv6 loopback, ULA (Tailscale's fd7a:115c:a1e0::/48),
# IPv6 link-local and NAT64 (which can embed any of the IPv4 ones).
BLOCKED_NETS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
        "64:ff9b::/96",
    )
)
# M4S Task 7: what a rebinding answer could still reach: the unspecified
# `::` (Linux dials it as the local host, like 0.0.0.0) with the rest of the
# deprecated IPv4-compatible block ::/96, the IPv4-translated block
# ::ffff:0:0:0/96, local-use NAT64 64:ff9b:1::/48 (it embeds IPv4 like
# 64:ff9b::/96) and IPv6 multicast ff00::/8 (the 224/4 twin).
BLOCKED_NETS += tuple(
    ipaddress.ip_network(n)
    for n in ("::/96", "::ffff:0:0:0/96", "64:ff9b:1::/48", "ff00::/8")
)
# end M4S Task 7
# M4S final fix B: 6to4 (2002::/16) and Teredo (2001::/32) embed an IPv4
# address (2002:a9fe:a9fe:: is 169.254.169.254), the deprecated site-local
# fec0::/10, the benchmarking range 198.18.0.0/15 and the IETF protocol
# block 192.0.0.0/24 (NAT64 discovery, 192.0.0.170/171): none is a public
# host a CONNECT should reach.
BLOCKED_NETS += tuple(
    ipaddress.ip_network(n)
    for n in ("2002::/16", "2001::/32", "fec0::/10", "198.18.0.0/15", "192.0.0.0/24")
)
# end M4S final fix B
MAX_HOSTS = 32


def normalise_host(raw: str) -> str:
    """Strip, lower-case ASCII and drop one trailing dot. A non-ASCII name
    is left as it is (never casefolded: the Kelvin sign folds to `k`), so it
    fails HOST_RE instead of matching a host nobody listed."""
    h = raw.strip()
    if h.isascii():
        h = h.lower()
    return h[:-1] if h.endswith(".") else h


def is_ip_literal(text: str) -> bool:
    """Any spelling of an address: dotted, IPv6, bracketed, and the
    inet_aton forms (2130706433, 0x7f000001, 0177.0.0.1, 127.1)."""
    t = text.strip("[]")
    try:
        ipaddress.ip_address(t)
        return True
    except ValueError:
        pass
    if not t.isascii() or any(c.isspace() for c in t):
        return False  # inet_aton may ignore trailing text after a space
    try:
        socket.inet_aton(t)
        return True
    except (OSError, ValueError):  # ValueError: an embedded NUL
        return False


def is_valid_host(host: str) -> bool:
    """True for an exact hostname as `validate_hosts` keeps it (already
    normalised): the proxy and `egress render` use this on each name."""
    if not isinstance(host, str) or not host.isascii():
        return False
    if is_ip_literal(host) or not HOST_RE.fullmatch(host):
        return False
    return not _NUMERIC_LABEL.fullmatch(host.rsplit(".", 1)[-1])


def is_blocked_address(ip: str) -> bool:
    """True when `ip` (an address, not a name) is in BLOCKED_NETS; an
    IPv4-mapped IPv6 address is checked as its IPv4 form."""
    a = ipaddress.ip_address(ip)
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped is not None:
        a = a.ipv4_mapped
    return any(a in n for n in BLOCKED_NETS)


def validate_hosts(raw: list[str], what: str) -> list[str]:
    """The normalised list, or ValueError naming `what` and the entry.
    A wildcard gets the spec's message (S2): "<what> takes exact hostnames;
    `*.npmjs.org` is a wildcard (M4S)"."""
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValueError(f"{what}: hosts must be strings")
        if "*" in item:
            raise ValueError(
                f"{what} takes exact hostnames; `{item}` is a wildcard (M4S)"
            )
        h = normalise_host(item)
        if not is_valid_host(h):
            shown = item if item.isprintable() else repr(item)
            raise ValueError(
                f"{what}: `{shown}` is not a hostname (no scheme, port or IP)"
            )
        out.append(h)
    if len(set(out)) != len(out):
        raise ValueError(f"{what}: duplicate host")
    if len(out) > MAX_HOSTS:
        raise ValueError(f"{what}: at most {MAX_HOSTS} hosts")
    return out
