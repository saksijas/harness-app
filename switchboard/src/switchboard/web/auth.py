from collections.abc import Callable
from urllib.parse import urlsplit

from fastapi import Header, HTTPException, Request

from switchboard.config import Settings


def require_login(settings: Settings) -> Callable[[str | None], None]:
    """Trust the Tailscale-User-Login header set by Tailscale Serve.

    The header proves identity only for requests that came through Tailscale
    Serve; anything that can open a connection to the API can send it with any
    value. On the host the API listens on an owner-only Unix socket (0600 in a
    0700 directory) and agents run as a separate OS user inside the bash
    sandbox, so they cannot connect (checked by `switchboard doctor`). Without
    worker isolation (a laptop), an agent's auto-allowed commands can reach the
    API and forge the header.
    """

    def dependency(
        tailscale_user_login: str | None = Header(default=None),
    ) -> None:
        if tailscale_user_login != settings.tailscale_login:
            raise HTTPException(status_code=403, detail="forbidden")

    return dependency


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def require_same_origin(request: Request) -> None:
    """Reject cross-site state-changing requests (CSRF).

    Tailscale injects the login header on any request the operator's browser
    sends, so a cross-site form POST would otherwise be authenticated. Requests
    with neither Sec-Fetch-Site nor Origin (curl, native apps) are allowed.
    """
    if request.method in SAFE_METHODS:
        return
    check_same_origin(request)


def check_same_origin(request: Request) -> None:
    """The same-origin check for any method (also GETs that hold a resource,
    such as a slot of the live event stream)."""
    site = request.headers.get("sec-fetch-site")
    if site is not None:  # the browser-set header decides alone
        if site not in ("same-origin", "none"):
            raise HTTPException(status_code=403, detail="cross-site request rejected")
        return
    origin = request.headers.get("origin")
    if origin is not None:
        host = request.headers.get("host", "")
        if urlsplit(origin).netloc.lower() != host.lower():
            raise HTTPException(status_code=403, detail="cross-origin request rejected")
