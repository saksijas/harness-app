"""FakeCircleCI: CircleCI's API (and its signed log URLs) behind
``httpx.MockTransport`` (081). Tests only; no network.

Strict: a request this fake does not know (method, host, path) answers 418
and is recorded in ``unknown``, so a client change it does not understand
fails a test instead of passing.

State (plain dicts, set by the test):
- ``builds[(project, job_number)] = {"steps": [{name, actions: [{name,
  status, failed, exit_code, output_url}]}]}`` (v1.1);
- ``outputs[url] = text`` (the signed URL's body: ``[{"message": text}]``), or
  ``bytes_out[url] = n`` for a streamed body of ``n`` bytes of JSON;
- ``workflows[id] = {"pipeline_id": pid, "jobs": [{name, type, status,
  job_number, approval_request_id}]}`` and ``pipelines[pid] = revision``;
- ``token``: the only token accepted (else 401).

``fail(op, kind, times=1, match="")``: op is ``build``, ``output``, ``jobs``,
``workflow``, ``pipeline`` or ``approve``; kind ``401``, ``404``, ``500``,
``timeout``, or (approve only) ``lost``: the approve lands, then its reply
times out. ``blackhole = True``: every request hangs until the caller gives
up (a CircleCI that accepts connections and never answers). Recorded:
``calls`` (method and path), ``approved`` (workflow, request id),
``token_leaks`` (a token sent anywhere but circleci.com/api).
An approve sets that job's status to ``success``. ``after_pipeline``: a
callable run once after the next pipeline read (a push mid-approve).
"""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx

API = "https://circleci.com/api"


class _Stream(httpx.AsyncByteStream):
    def __init__(self, size: int) -> None:
        self.size = size
        self.sent = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        head = b'[{"message":"'
        yield head
        self.sent += len(head)
        chunk = b"x" * 65536
        while self.sent < self.size:
            yield chunk
            self.sent += len(chunk)
        yield b'"}]'


class FakeCircleCI:
    def __init__(self, token: str = "circle-fake-token-0123456789") -> None:
        self.token = token
        self.builds: dict[tuple[str, int], dict] = {}
        self.outputs: dict[str, str] = {}
        self.bytes_out: dict[str, int] = {}
        self.streams: dict[str, _Stream] = {}
        self.workflows: dict[str, dict] = {}
        self.pipelines: dict[str, str] = {}
        self.faults: dict[str, list[tuple[str, str]]] = {}
        self.calls: list[str] = []
        self.approved: list[tuple[str, str]] = []
        self.token_leaks: list[str] = []
        self.unknown: list[str] = []
        # called once after a pipeline read (a push landing mid-approve)
        self.after_pipeline: Callable[[], None] | None = None
        self.blackhole = False

    def fail(self, op: str, kind: str, times: int = 1, match: str = "") -> None:
        """The next `times` `op` requests whose URL holds `match` fail."""
        self.faults.setdefault(op, []).extend([(kind, match)] * times)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle_async)

    async def _handle_async(self, request: httpx.Request) -> httpx.Response:
        if self.blackhole:
            self.calls.append(f"HANG {request.method} {request.url}")
            await asyncio.Event().wait()  # never set: only a cancel ends it
        return self._handle(request)

    def _fault(self, op: str, request: httpx.Request) -> httpx.Response | None:
        queue = self.faults.get(op) or []
        at = next((i for i, (_, m) in enumerate(queue) if m in str(request.url)), None)
        if at is None:
            return None
        kind, _ = queue.pop(at)
        if kind == "timeout":
            raise httpx.ReadTimeout("fake timeout CANARY", request=request)
        return httpx.Response(int(kind), text=f"fake {kind} CANARY")

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append(f"{request.method} {url.removeprefix(API)}")
        sent = request.headers.get("Circle-Token")
        if not url.startswith(API + "/"):
            if sent is not None:
                self.token_leaks.append(url)
            return self._output(url, request)
        if sent != self.token:
            return httpx.Response(401, text="Invalid token CANARY")
        path = url.removeprefix(API).split("?", 1)[0]
        parts = path.strip("/").split("/")
        if request.method == "GET" and parts[:3] == ["v1.1", "project", "gh"]:
            if (r := self._fault("build", request)) is not None:
                return r
            key = ("/".join(parts[2:5]), int(parts[5]))
            build = self.builds.get(key)
            if build is None:
                return httpx.Response(404, text="Build not found")
            return httpx.Response(200, json=build)
        if request.method == "GET" and parts[:2] == ["v2", "workflow"]:
            wf = self.workflows.get(parts[2])
            if len(parts) == 4 and parts[3] == "job":
                if (r := self._fault("jobs", request)) is not None:
                    return r
                if wf is None:
                    return httpx.Response(404, json={"message": "not found"})
                return httpx.Response(
                    200, json={"items": wf["jobs"], "next_page_token": None}
                )
            if len(parts) == 3:
                if (r := self._fault("workflow", request)) is not None:
                    return r
                if wf is None:
                    return httpx.Response(404, json={"message": "not found"})
                return httpx.Response(
                    200, json={"id": parts[2], "pipeline_id": wf["pipeline_id"]}
                )
        if request.method == "GET" and parts[:2] == ["v2", "pipeline"]:
            if (r := self._fault("pipeline", request)) is not None:
                return r
            rev = self.pipelines.get(parts[2])
            if rev is None:
                return httpx.Response(404, json={"message": "not found"})
            if self.after_pipeline is not None:
                hook, self.after_pipeline = self.after_pipeline, None
                hook()
            return httpx.Response(200, json={"id": parts[2], "vcs": {"revision": rev}})
        if (
            request.method == "POST"
            and parts[:2] == ["v2", "workflow"]
            and len(parts) == 5
            and parts[3] == "approve"
        ):
            queue = self.faults.get("approve") or []
            lost = bool(queue) and queue[0][0] == "lost" and queue[0][1] in url
            if lost:
                queue.pop(0)
            elif (r := self._fault("approve", request)) is not None:
                return r
            wf = self.workflows.get(parts[2])
            job = next(
                (j for j in (wf or {}).get("jobs", [])
                 if j.get("approval_request_id") == parts[4]),
                None,
            )  # fmt: skip
            if job is None or job.get("status") != "on_hold":
                return httpx.Response(400, json={"message": "not on hold"})
            job["status"] = "success"
            self.approved.append((parts[2], parts[4]))
            if lost:
                raise httpx.ReadTimeout("fake lost reply CANARY", request=request)
            return httpx.Response(202, json={"message": "Accepted."})
        self.unknown.append(f"{request.method} {url}")
        return httpx.Response(418, text="fake circleci: unknown request")

    def _output(self, url: str, request: httpx.Request) -> httpx.Response:
        if (r := self._fault("output", request)) is not None:
            return r
        if url in self.bytes_out:
            stream = _Stream(self.bytes_out[url])
            self.streams[url] = stream
            return httpx.Response(200, stream=stream)
        text = self.outputs.get(url)
        if text is None:  # an expired signed URL
            return httpx.Response(404, text="NoSuchKey CANARY")
        return httpx.Response(200, content=json.dumps([{"message": text}]).encode())

    # helpers for a scenario ---------------------------------------------------

    def job(
        self,
        project: str,
        number: int,
        *,
        step: str = "Run tests",
        log: str = "",
        exit_code: int = 1,
        url: str | None = None,
    ) -> str:
        """A failed CircleCI job whose failing step printed `log`; its URL."""
        out = url or f"https://circle-output.example.com/{project}/{number}/out"
        self.builds[(project, number)] = {
            "steps": [
                {"name": "Checkout", "actions": [{"name": "Checkout",
                                                  "status": "success"}]},
                {"name": step, "actions": [{
                    "name": step, "status": "failed", "failed": True,
                    "exit_code": exit_code, "output_url": out,
                }]},
            ]
        }  # fmt: skip
        if log:
            self.outputs[out] = log
        return out

    def hold(
        self,
        workflow_id: str,
        *,
        name: str,
        revision: str,
        request_id: str,
        status: str = "on_hold",
    ) -> None:
        pid = f"{workflow_id[:-4]}feed"
        self.workflows[workflow_id] = {
            "pipeline_id": pid,
            "jobs": [{"name": name, "type": "approval", "status": status,
                      "approval_request_id": request_id}],
        }  # fmt: skip
        self.pipelines[pid] = revision

    def summary(self) -> dict[str, Any]:
        return {
            "calls": list(self.calls),
            "approved": [list(a) for a in self.approved],
            "token_leaks": list(self.token_leaks),
            "unknown": list(self.unknown),
        }
