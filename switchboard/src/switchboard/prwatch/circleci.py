"""081: CircleCI for the CI watcher (spec 2026-11-12-081 D5, D6).

The calls (shapes from control-center server/circleci.ts, measured against
the live API on 2026-09-23):

- `GET  /api/v2/workflow/{id}/job` -> `items[]{name,type,status,job_number,
  approval_request_id}` (an approval job: `type approval`, `status on_hold`);
- `GET  /api/v2/workflow/{id}` -> `{pipeline_id}`, then `GET
  /api/v2/pipeline/{id}` -> `{vcs: {revision}}`: the commit the workflow runs
  for (the approve's head guard);
- `POST /api/v2/workflow/{id}/approve/{approval_request_id}` -> 202;
- `GET  /api/v1.1/project/{gh/o/r}/{job}` -> `steps[].actions[]{name,status,
  failed,exit_code,output_url}`; the failing action's `output_url` is a
  signed URL, fetched WITHOUT the token -> `[{message}]`.

The token is a credential reference resolved per client (never stored
elsewhere), sent only to `https://circleci.com/api/`, and never put in an
error, a log line or a saved file. Errors are `CircleError(kind, status)`
with a fixed phrase; CircleCI's own text is never kept.

One client serves one watcher pass. After its first `timeout` or `down`, the
client makes no more calls: each later call raises `CircleError(kind,
skipped=True)` at once, so a CircleCI outage costs a pass one call's timeout,
not one per check. A signed log URL's body is read within OUTPUT_SECONDS in
all (httpx's timeout is per read, and a slow trickle never ends otherwise).
"""

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from switchboard.pr_review.config import CredentialRef

API = "https://circleci.com/api"
TIMEOUT_SECONDS = 20.0
OUTPUT_SECONDS = 30.0
PAGES_MAX = 5

ErrorKind = Literal["auth", "not_found", "down", "timeout", "junk", "no_token", "big"]
PHRASES: dict[str, str] = {
    "auth": "CircleCI refused the token",
    "not_found": "The log is no longer available",
    "down": "CircleCI did not answer",
    "timeout": "CircleCI timed out",
    "junk": "CircleCI's answer was not as expected",
    "no_token": "No CircleCI token is set (pr_watch.ci.circleci_token)",
    "big": "The log is too large to read here; open it on CircleCI",
}
_ID = re.compile(r"^[0-9a-f-]{36}$")
_PROJECT = re.compile(r"^gh/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

# Test seams: the httpx transport (tests/fakes/fake_circleci.py) and how a
# credential reference becomes the token (pr_review/secrets.resolve_secret).
TRANSPORT: httpx.AsyncBaseTransport | None = None


def _resolve(ref: CredentialRef) -> str:
    from switchboard.pr_review.secrets import resolve_secret

    return resolve_secret(ref)


RESOLVE: Callable[[CredentialRef], str] = _resolve


class CircleError(Exception):
    def __init__(
        self, kind: ErrorKind, status: int | None = None, *, skipped: bool = False
    ) -> None:
        self.kind: ErrorKind = kind
        self.status = status
        # True: not tried (CircleCI did not answer earlier in this pass)
        self.skipped = skipped
        super().__init__(self.phrase())

    def phrase(self) -> str:
        text = PHRASES[self.kind]
        return f"{text} (HTTP {self.status})" if self.status else text


@dataclass(frozen=True)
class WorkflowJob:
    name: str
    type: str
    status: str
    job_number: int | None
    approval_request_id: str | None


@dataclass(frozen=True)
class FailedLog:
    step: str | None
    exit_code: int | None
    text: str  # raw, untrusted: the caller redacts and caps it
    note: str | None = None


def token_of(ref: CredentialRef) -> str:
    """The token, or CircleError("no_token") (the reference text is not kept)."""
    try:
        token = RESOLVE(ref)
    except Exception:
        raise CircleError("no_token") from None
    if not token:
        raise CircleError("no_token")
    return token


class CircleClient:
    def __init__(self, token: str, *, max_bytes: int) -> None:
        self._token = token
        self._max = max_bytes
        self._broken: CircleError | None = None  # the pass's first timeout/down
        self._http = httpx.AsyncClient(
            transport=TRANSPORT, timeout=TIMEOUT_SECONDS, follow_redirects=False
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "CircleClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    @property
    def token(self) -> str:
        """For redaction only: the value to scrub out of saved text."""
        return self._token

    @property
    def broken(self) -> bool:
        """CircleCI timed out or was down earlier in this pass."""
        return self._broken is not None

    def _check(self) -> None:
        if self._broken is not None:
            raise CircleError(self._broken.kind, self._broken.status, skipped=True)

    def _fail(self, kind: ErrorKind, status: int | None = None) -> CircleError:
        exc = CircleError(kind, status)
        if kind in ("timeout", "down"):
            self._broken = exc
        return exc

    async def _call(self, method: str, path: str) -> Any:
        self._check()
        url = f"{API}{path}"
        try:
            res = await self._http.request(
                method, url, headers={"Circle-Token": self._token,
                                      "Accept": "application/json"},
            )  # fmt: skip
        except httpx.TimeoutException:
            raise self._fail("timeout") from None
        except httpx.HTTPError:
            raise self._fail("down") from None
        if res.status_code in (401, 403):
            raise CircleError("auth", res.status_code)
        if res.status_code == 404:
            raise CircleError("not_found", 404)
        if res.status_code >= 500 or res.status_code == 429:
            raise self._fail("down", res.status_code)
        if res.status_code >= 300:
            raise CircleError("junk", res.status_code)
        try:
            return res.json()
        except ValueError:
            raise CircleError("junk") from None

    async def workflow_jobs(self, workflow_id: str) -> list[WorkflowJob]:
        if not _ID.match(workflow_id):
            raise ValueError("bad workflow id")
        jobs: list[WorkflowJob] = []
        token = ""
        for _ in range(PAGES_MAX):
            suffix = f"?page-token={token}" if token else ""
            obj = await self._call("GET", f"/v2/workflow/{workflow_id}/job{suffix}")
            items = obj.get("items") if isinstance(obj, dict) else None
            if not isinstance(items, list):
                raise CircleError("junk")
            for it in items:
                if not isinstance(it, dict) or not isinstance(it.get("name"), str):
                    raise CircleError("junk")
                num = it.get("job_number")
                req = it.get("approval_request_id")
                jobs.append(
                    WorkflowJob(
                        name=it["name"], type=str(it.get("type") or ""),
                        status=str(it.get("status") or ""),
                        job_number=num if isinstance(num, int) else None,
                        approval_request_id=req if isinstance(req, str) else None,
                    )
                )  # fmt: skip
            nxt = obj.get("next_page_token")
            if not isinstance(nxt, str) or not re.fullmatch(r"[A-Za-z0-9_=-]+", nxt):
                break
            token = nxt
        return jobs

    async def workflow_revision(self, workflow_id: str) -> str | None:
        """The commit sha the workflow's pipeline runs for (None: not said)."""
        if not _ID.match(workflow_id):
            raise ValueError("bad workflow id")
        wf = await self._call("GET", f"/v2/workflow/{workflow_id}")
        pid = wf.get("pipeline_id") if isinstance(wf, dict) else None
        if not isinstance(pid, str) or not _ID.match(pid):
            raise CircleError("junk")
        pipe = await self._call("GET", f"/v2/pipeline/{pid}")
        vcs = pipe.get("vcs") if isinstance(pipe, dict) else None
        rev = vcs.get("revision") if isinstance(vcs, dict) else None
        return rev if isinstance(rev, str) else None

    async def approve(self, workflow_id: str, approval_request_id: str) -> None:
        if not _ID.match(workflow_id) or not _ID.match(approval_request_id):
            raise ValueError("bad approval ids")
        await self._call(
            "POST", f"/v2/workflow/{workflow_id}/approve/{approval_request_id}"
        )

    async def job_failed_log(self, project: str, job_number: int) -> FailedLog:
        """The first failed action of the job and its output (raw text)."""
        if not _PROJECT.match(project) or job_number < 1:
            raise ValueError("bad job")
        build = await self._call("GET", f"/v1.1/project/{project}/{job_number}")
        steps = build.get("steps") if isinstance(build, dict) else None
        if not isinstance(steps, list):
            raise CircleError("junk")
        for step in steps:
            actions = step.get("actions") if isinstance(step, dict) else None
            for a in actions if isinstance(actions, list) else []:
                if not isinstance(a, dict):
                    continue
                failed = a.get("failed") is True or a.get("status") in (
                    "failed", "timedout", "infrastructure_fail",
                )  # fmt: skip
                if not failed:
                    continue
                name = a.get("name") or step.get("name")
                code = a.get("exit_code")
                text = await self._output(a.get("output_url"))
                return FailedLog(
                    step=name if isinstance(name, str) else None,
                    exit_code=code if isinstance(code, int) else None,
                    text=text,
                )
        return FailedLog(None, None, "", note="no failed step in the build")

    async def _output(self, url: Any) -> str:
        """A failed action's output, from its signed URL, without the token.
        Over `max_bytes` it is not read (CircleError big)."""
        if not isinstance(url, str) or urlsplit(url).scheme != "https":
            raise CircleError("not_found")
        self._check()
        data = bytearray()
        try:
            async with asyncio.timeout(OUTPUT_SECONDS):
                async with self._http.stream("GET", url) as res:
                    if res.status_code in (403, 404, 410):  # an expired signed URL
                        raise CircleError("not_found", res.status_code)
                    if res.status_code >= 300:
                        raise self._fail("down", res.status_code)
                    async for chunk in res.aiter_bytes():
                        data += chunk
                        if len(data) > self._max:
                            raise CircleError("big")
        except (httpx.TimeoutException, TimeoutError):
            raise self._fail("timeout") from None
        except httpx.HTTPError:
            raise self._fail("down") from None
        try:
            parts = json.loads(bytes(data))
        except ValueError:
            raise CircleError("junk") from None
        if not isinstance(parts, list):
            raise CircleError("junk")
        return "".join(
            str(p.get("message") or "") for p in parts if isinstance(p, dict)
        )
