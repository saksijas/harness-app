from collections.abc import Callable
from urllib.parse import urlsplit

from fastapi import Header, HTTPException, Request

from switchboard.config import Settings


def require_login(settings: Settings) -> Callable[[str | None], None]:
    """Trust the Tailscale-User-Login header set by Tailscale Serve.

    Threat model (M1): this header proves identity only for requests that came
    through Tailscale Serve. Anything that can open a connection to the
    loopback bind address can send it with any value. Agent workers run as
    the daemon's OS user, and auto-allowed commands that execute repo code
    (plus auto-allowed worktree edits) amount to arbitrary code execution, so
    a worker can reach this API and forge the header. Before deploying (M2),
    run workers under a separate OS user / sandbox that cannot reach the API.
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
