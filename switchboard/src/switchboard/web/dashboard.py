"""Serve the built dashboard (web-ui/dist) under /app/ on the API's origin.

Everything under /app/ (the app shell and the build files) needs the
Tailscale header, the daemon's one lock (no sign-in: user decision). Build
files contain no data. Paths are resolved inside dist; anything that escapes
it (`..`, a symlink) is a 404.
"""

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, RedirectResponse

from switchboard.config import Settings
from switchboard.web.auth import require_login, require_same_origin

# Vite fingerprints everything under assets/: cache it for good. Everything
# else (index.html, sw.js, the manifest) must be revalidated, or an update
# never reaches the phone.
IMMUTABLE = "public, max-age=31536000, immutable"
REVALIDATE = "no-cache"


def dashboard_built(dist: Path) -> bool:
    return (dist / "index.html").is_file()


def _inside(root: Path, path: str) -> Path | None:
    try:
        candidate = (root / path).resolve()
    except ValueError:  # an embedded null byte (/app/%00)
        return None
    if candidate != root and root in candidate.parents and candidate.is_file():
        return candidate
    return None


# 087 T8
def _vendored(root: Path, file: Path) -> bool:
    """Whether `file` (resolved, inside `root`) is under `root/vendor`, in
    any letter case."""
    parts = file.relative_to(root).parts
    return len(parts) > 1 and parts[0].casefold() == "vendor"


# end 087 T8


def dashboard_router(dist: Path, settings: Settings) -> APIRouter:
    root = dist.resolve()
    router = APIRouter(
        include_in_schema=False,
        dependencies=[
            Depends(require_login(settings)),
            Depends(require_same_origin),
        ],
    )

    @router.get("/app")
    async def app_root() -> RedirectResponse:
        return RedirectResponse("/app/", status_code=308)

    @router.get("/app/{path:path}")
    async def app_file(path: str) -> FileResponse:
        if "\x00" in path:  # never a file and never a dashboard route
            raise HTTPException(404, "not found")
        file = _inside(root, path) if path else None
        # 087 T8: dist/vendor/ holds the Mermaid build for Core's headless
        # renderer (docpages/mermaid.py), never a dashboard file: not served
        # (by case-folded first part: macOS paths are case-insensitive)
        if file is not None and _vendored(root, file):
            raise HTTPException(404, "not found")
        # end 087 T8
        if file is not None and file.name != "index.html":
            cache = IMMUTABLE if path.startswith("assets/") else REVALIDATE
            return FileResponse(file, headers={"Cache-Control": cache})
        if file is None and "." in path.rsplit("/", 1)[-1]:
            raise HTTPException(404, "not found")  # a missing file, not a route
        # Any other path is a dashboard route: the SPA shell handles it.
        return FileResponse(root / "index.html", headers={"Cache-Control": REVALIDATE})

    return router
