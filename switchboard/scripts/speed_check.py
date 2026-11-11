"""Time every parameterless API read against a running daemon (083 S3).

Rule (AGENTS.md, "Reads are fast"): a warm read is under 500 ms.
Exit 1 when any warm read takes 500 ms or more. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BUDGET_MS = 500.0
_GET = re.compile(r"@(\w+)\.get\(\s*[\"']([^\"']*)[\"']")
_PREFIX = re.compile(
    r"(\w+)\s*=\s*APIRouter\(\s*(?:[^)]*?)prefix\s*=\s*[\"']([^\"']*)[\"']"
)


def collect_paths(web_dir: Path) -> list[str]:
    """GET paths without a path parameter, under /api, sorted and unique.

    Scans every .py file under web_dir (recursively) for `@<name>.get(...)`,
    adding the prefix of `<name> = APIRouter(prefix=...)` from the same file.
    """
    found: set[str] = set()
    for src in sorted(web_dir.rglob("*.py")):
        text = src.read_text(encoding="utf-8")
        prefixes = {name: pre for name, pre in _PREFIX.findall(text)}
        for name, path in _GET.findall(text):
            if "{" in path:
                continue
            found.add("/api" + prefixes.get(name, "") + path)
    return sorted(found)


def openapi_paths(doc: dict) -> list[str]:
    """GET paths without a path parameter from an OpenAPI document."""
    return sorted(
        k for k, v in doc.get("paths", {}).items() if "get" in v and "{" not in k
    )


def load_openapi(base: str, login: str, repo_file: Path | None) -> list[str] | None:
    """The daemon's /openapi.json, else the repo file; None when neither works."""
    req = urllib.request.Request(
        base.rstrip("/") + "/openapi.json", headers={"Tailscale-User-Login": login}
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return openapi_paths(json.loads(resp.read()))
    except (OSError, ValueError):
        pass
    if repo_file is not None and repo_file.is_file():
        try:
            return openapi_paths(json.loads(repo_file.read_text(encoding="utf-8")))
        except ValueError:
            return None
    return None


def read_login(config: Path) -> str:
    for line in config.read_text(encoding="utf-8").splitlines():
        m = re.match(r"\s*tailscale_login:\s*(\S+)", line)
        if m:
            return m.group(1).strip("\"'")
    raise SystemExit(f"no tailscale_login in {config}")


def timed_get(
    base: str, path: str, login: str, timeout: float
) -> tuple[float, int, int]:
    """Return (ms, status, bytes). Errors give status 0 (or the HTTP code)."""
    req = urllib.request.Request(
        base.rstrip("/") + path, headers={"Tailscale-User-Login": login}
    )
    start = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            if "text/event-stream" in resp.headers.get("Content-Type", ""):
                body = b""  # a stream never ends: time the headers only
            else:
                body = resp.read()
    except urllib.error.HTTPError as err:
        body, status = err.read(), err.code
    except (urllib.error.URLError, OSError):
        body, status = b"", 0
    return (time.perf_counter() - start) * 1000.0, status, len(body)


def run(base: str, paths: list[str], login: str, timeout: float = 30.0) -> list[dict]:
    rows = []
    for path in paths:
        cold_ms, status, size = timed_get(base, path, login, timeout)
        warm_ms, _, _ = timed_get(base, path, login, timeout)
        rows.append(
            {
                "path": path,
                "status": status,
                "cold_ms": round(cold_ms, 1),
                "warm_ms": round(warm_ms, 1),
                "bytes": size,
            }
        )
    return rows


def main(argv: list[str] | None = None) -> int:
    here = Path(__file__).resolve().parent.parent
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", default="http://127.0.0.1:8700")
    ap.add_argument(
        "--config",
        type=Path,
        default=Path.home() / "switchboard-config" / "switchboard.yaml",
    )
    ap.add_argument("--out", type=Path, default=Path.cwd())
    ap.add_argument("--web-dir", type=Path, default=None)
    ap.add_argument(
        "--openapi",
        type=Path,
        default=None,
        help="OpenAPI file used when the daemon does not serve /openapi.json",
    )
    args = ap.parse_args(argv)

    login = read_login(args.config)
    repo_openapi = args.openapi or (
        here / "web-ui" / "openapi.json" if args.web_dir is None else None
    )
    paths = load_openapi(args.base, login, repo_openapi)
    if not paths:
        paths = collect_paths(args.web_dir or here / "src" / "switchboard" / "web")
    rows = run(args.base, paths, login)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "speed-check.json").write_text(
        json.dumps({"budget_ms": BUDGET_MS, "reads": rows}, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"{'warm ms':>9} {'cold ms':>9} {'bytes':>9} {'st':>4}  path")
    for r in sorted(rows, key=lambda r: r["warm_ms"], reverse=True)[:10]:
        print(
            f"{r['warm_ms']:9.1f} {r['cold_ms']:9.1f} {r['bytes']:9d} "
            f"{r['status']:4d}  {r['path']}"
        )
    slow = [r for r in rows if r["warm_ms"] >= BUDGET_MS]
    print(f"{len(rows)} reads, {len(slow)} at or over {BUDGET_MS:.0f} ms warm")
    bad = [r for r in rows if r["status"] == 0 or r["status"] >= 500]
    if bad or not any(200 <= r["status"] < 300 for r in rows):
        for r in bad:
            print(f"FAILED status {r['status']}: {r['path']}", file=sys.stderr)
        print(
            "daemon unreachable or erroring: the timings mean nothing",
            file=sys.stderr,
        )
        return 2
    return 1 if slow else 0


if __name__ == "__main__":
    sys.exit(main())
