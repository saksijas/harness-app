from collections.abc import Callable

from fastapi import Header, HTTPException

from switchboard.config import Settings


def require_login(settings: Settings) -> Callable[[str | None], None]:
    def dependency(
        tailscale_user_login: str | None = Header(default=None),
    ) -> None:
        if tailscale_user_login != settings.tailscale_login:
            raise HTTPException(status_code=403, detail="forbidden")

    return dependency
