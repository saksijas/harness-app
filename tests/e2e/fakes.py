"""INFRA-580: recording fakes at the harness's true external boundaries.

Every fake here replaces ONE external system at the narrowest seam the
production composition already constructs it through, so everything above
the seam -- the CLI, the services, the durable stores, the real git
repository -- runs as production runs it:

- Keychain: every module-level ``Keychain`` the CLI constructs.
- Linear: the ``LinearIssueReader`` the CLI builds for issue reads, and
  every ``LinearGraphQLTransport`` (status projections).
- GitHub: every ``HttpxGitHubTransport`` (pulls tracked against the real
  bare ``origin``; merges are real merge commits there).
- CircleCI: every ``HttpxCircleCiTransport`` (pipelines derived from the
  commits on ``origin``).
- Codex: every ``CodexRpcClient`` (App Server + desktop owner control), the
  ``codex queue`` subprocess, and desktop IPC socket discovery -- so a
  developer host's live Codex is never reached.

Existing fakes are reused, not copied (see ``tests/test_stacked_candidates``,
``tests/test_codex_queue``); this module only binds them to the seams.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import types
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest


def replace_everywhere(
    monkeypatch: pytest.MonkeyPatch, original: Any, replacement: Any
) -> list[str]:
    """Replace every ``hermes_orchestrator`` module attribute that IS
    ``original`` (an imported class or function) with ``replacement``.

    Production modules import collaborators by name, so a boundary class
    is bound in each importing module; patching only its home module would
    leave the other bindings live."""

    patched: list[str] = []
    for name, module in list(sys.modules.items()):
        if not name.startswith("hermes_orchestrator") or module is None:
            continue
        for attribute, value in list(vars(module).items()):
            if value is original:
                monkeypatch.setattr(module, attribute, replacement)
                patched.append(f"{name}.{attribute}")
    return patched


@dataclass
class FakeKeychain:
    """Answers every read with a fixed fake token and records the read."""

    reads: list[tuple[str, str]] = field(default_factory=list)

    def __call__(self, *args: Any, **kwargs: Any) -> FakeKeychain:
        # Stands in for the ``Keychain`` CLASS: ``Keychain()`` returns this.
        return self

    def read(self, service: str, account: str) -> str:
        self.reads.append((service, account))
        return f"fake-token-for-{service}"


@dataclass
class FakeLinear:
    """Linear's issue read: one status per issue (default ``In Progress``)."""

    statuses: dict[str, str] = field(default_factory=dict)
    reads: list[str] = field(default_factory=list)

    def reader(self, token: str, **kwargs: Any) -> FakeLinear:
        # Stands in for ``LinearIssueReader(token)``.
        return self

    def get_issue(self, issue_id: str) -> Any:
        self.reads.append(issue_id)
        return types.SimpleNamespace(
            identifier=issue_id, status=self.statuses.get(issue_id, "In Progress")
        )


def _linear_graphql_base() -> type:
    # Reused, not copied: the recording GraphQL transport the Linear
    # client's own tests drive (issue read + issueUpdate).
    from tests.test_linear import RecordingLinearTransport

    return RecordingLinearTransport


class FakeLinearGraphQL(_linear_graphql_base()):  # type: ignore[misc]
    """Linear's GraphQL boundary (projections), recorded."""

    def transport(self, token: str, **kwargs: Any) -> FakeLinearGraphQL:
        # Stands in for ``LinearGraphQLTransport(token)``.
        return self

    def projected_states(self) -> list[str]:
        return [
            str(variables["input"]["stateId"])
            for variables in self.variables
            if "stateId" in variables.get("input", {})
        ]


def _github_base() -> type:
    # Reused, not copied: the scripted list/create GitHub HTTP transport
    # the candidate-submit publication tests already drive.
    from tests.test_cli import _Infra381FakeGitHubTransport

    return _Infra381FakeGitHubTransport


class FakeGitHub(_github_base()):  # type: ignore[misc]
    """GitHub's REST boundary for one repository, recorded.

    Extends the reused list/create transport so it tracks the REAL bare
    ``origin`` repository: a created pull's head/base sha are the refs
    actually pushed there, the single-pull read reports them, and the
    merge call performs a real merge commit on ``origin``'s base branch.
    Every request is recorded."""

    def __init__(self, *, repository: str, origin: Path | None = None) -> None:
        super().__init__(repository=repository)
        self.origin = origin
        self.requests: list[tuple[str, str, dict[str, str], Any]] = []

    def _ref(self, name: str) -> str:
        assert self.origin is not None, "FakeGitHub.origin is not bound"
        return _git(self.origin, "rev-parse", f"refs/heads/{name}")

    def request(
        self, method: str, path: str, *, query: Any = None, body: Any = None
    ) -> Any:
        from hermes_orchestrator.github import GitHubResponse

        self.requests.append((method, path, dict(query or {}), body))
        pulls = f"/repos/{self.repository}/pulls"
        if method == "POST" and path == pulls and self.origin is not None:
            self.create_head_sha = self._ref(str((body or {}).get("head", "")))
            response = super().request(method, path, query=query, body=body)
            response.payload["base"]["sha"] = self._ref(str(body["base"]))
            return response
        if path.startswith(pulls + "/") and not self.offline:
            rest = path[len(pulls) + 1 :].split("/")
            pull = next((p for p in self.pulls if str(p["number"]) == rest[0]), None)
            if pull is None:
                return GitHubResponse(404, {"message": "not found"})
            if method == "GET" and len(rest) == 1:
                self._refresh(pull)
                return GitHubResponse(200, pull)
            if method == "PUT" and rest[1:] == ["merge"]:
                return self._merge(pull, dict(body or {}))
        return super().request(method, path, query=query, body=body)

    def _refresh(self, pull: dict[str, Any]) -> None:
        if self.origin is None or pull["merged"]:
            return
        pull["base"]["sha"] = self._ref(pull["base"]["ref"])
        pull["mergeable"] = True

    def _merge(self, pull: dict[str, Any], body: dict[str, Any]) -> Any:
        from hermes_orchestrator.github import GitHubResponse

        expected = body.get("sha")
        if expected is not None and expected != pull["head"]["sha"]:
            return GitHubResponse(409, {"message": "Head branch was modified"})
        base = pull["base"]["ref"]
        tree = _git(
            self.origin, "merge-tree", "--write-tree", base, pull["head"]["sha"]
        )
        commit = _git(
            self.origin,
            "commit-tree",
            tree,
            "-p",
            self._ref(base),
            "-p",
            pull["head"]["sha"],
            "-m",
            f"Merge pull request #{pull['number']}",
        )
        _git(self.origin, "update-ref", f"refs/heads/{base}", commit)
        pull.update(state="closed", merged=True, merge_commit_sha=commit)
        return GitHubResponse(
            200, {"sha": commit, "merged": True, "message": "Pull Request merged"}
        )


def _git(cwd: Path, *arguments: str) -> str:
    return subprocess.run(
        ("git", *arguments),
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={
            "GIT_AUTHOR_NAME": "GitHub",
            "GIT_AUTHOR_EMAIL": "noreply@github.invalid",
            "GIT_COMMITTER_NAME": "GitHub",
            "GIT_COMMITTER_EMAIL": "noreply@github.invalid",
            "GIT_AUTHOR_DATE": "2026-08-30T12:00:00+00:00",
            "GIT_COMMITTER_DATE": "2026-08-30T12:00:00+00:00",
            "PATH": os.environ.get("PATH", ""),
        },
    ).stdout.strip()


def _circleci_base() -> type:
    # Reused, not copied: the recording CircleCI transport the CircleCI
    # client's own tests drive (its ``calls`` log).
    from tests.test_circleci import FakeTransport

    return FakeTransport


class FakeCircleCi(_circleci_base()):  # type: ignore[misc]
    """CircleCI's REST boundary, recorded, answering from the real bare
    ``origin``: every commit reachable from a queried branch has one
    pipeline whose single ``build`` workflow reports ``workflow_status``
    (``success`` by default; ``status_by_sha`` overrides one commit,
    e.g. a red merge). Ids are derived from the sha, so a re-run
    observes identical pipelines."""

    def __init__(self, origin: Path | None = None) -> None:
        super().__init__()
        self.origin = origin
        self.workflow_status = "success"
        self.status_by_sha: dict[str, str] = {}
        self._pipeline_sha: dict[str, str] = {}
        self._workflow_sha: dict[str, str] = {}

    def _status(self, sha: str | None) -> str:
        return self.status_by_sha.get(sha or "", self.workflow_status)

    @staticmethod
    def _uuid(kind: str, sha: str) -> str:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{kind}:{sha}"))

    def request(self, method: str, path: str, *, query: Any = None) -> Any:
        from hermes_orchestrator.circleci import CircleCiResponse

        self.calls.append((method, path, query))
        parts = path.strip("/").split("/")
        if method == "GET" and parts[0] == "project" and parts[-1] == "pipeline":
            branch = str((query or {})["branch"])
            assert self.origin is not None, "FakeCircleCi.origin is not bound"
            shas = _git(self.origin, "rev-list", f"refs/heads/{branch}").split()
            for sha in shas:
                self._pipeline_sha[self._uuid("pipeline", sha)] = sha
            items = [
                {
                    "id": self._uuid("pipeline", sha),
                    "number": len(shas) - index,
                    "state": "created",
                    "created_at": "2026-09-01T00:00:00Z",
                    "vcs": {"revision": sha, "branch": branch},
                }
                for index, sha in enumerate(shas)
            ]
            return CircleCiResponse(200, {"items": items, "next_page_token": None})
        if method == "GET" and parts[0] == "pipeline" and parts[-1] == "workflow":
            pipeline_id = parts[1]
            sha = self._pipeline_sha.get(pipeline_id)
            workflow_id = self._uuid("workflow", pipeline_id)
            if sha is not None:
                self._workflow_sha[workflow_id] = sha
            workflow = {
                "id": workflow_id,
                "name": "build",
                "status": self._status(sha),
                "pipeline_id": pipeline_id,
            }
            return CircleCiResponse(200, {"items": [workflow], "next_page_token": None})
        if method == "GET" and parts[0] == "workflow" and parts[-1] == "job":
            job = {
                "name": "test",
                "status": self._status(self._workflow_sha.get(parts[1])),
                "job_number": 1,
                "type": "build",
            }
            return CircleCiResponse(200, {"items": [job], "next_page_token": None})
        return CircleCiResponse(404, {"message": "not found"})


def _codex_base() -> type:
    # Reused, not copied: the schema-faithful App Server fake the Codex
    # Merger's own tests drive (unknown methods/params raise).
    from tests.test_codex_merger import FakeRpc

    return FakeRpc


class FakeCodexAppServer(_codex_base()):  # type: ignore[misc]
    """The Codex App Server (and the desktop owner endpoint), recorded.

    One instance answers every ``CodexRpcClient`` the composition builds:
    the merger's long-lived stdio client (the reused ``FakeRpc`` surface)
    and the short-lived owner-control connection the queued-turn start
    uses (the reused ``FakeQueueRpc``, whose listing the fake ``codex
    queue`` process appends to)."""

    def __init__(self) -> None:
        super().__init__()
        from tests.test_codex_queue import FakeQueueRpc

        class DrainingQueueRpc(FakeQueueRpc):
            """A started queue item becomes a turn and leaves the queue,
            as the real App Server does, so a later wake can be head."""

            async def request(
                self, method: str, params: dict[str, Any] | None, timeout: float
            ) -> dict[str, Any]:
                result = await super().request(method, params, timeout)
                if method == "thread/queue/start" and params is not None:
                    self.listing["items"] = [
                        item
                        for item in self.listing.get("items", [])
                        if item.get("id") != params.get("queueItemId")
                    ]
                return result

        self.queue = DrainingQueueRpc()
        self.commands: list[tuple[str, ...]] = []

    def client(self, command: Any, **kwargs: Any) -> Any:
        # Stands in for ``CodexRpcClient(command, ...)``: the owner-control
        # command gets the reused short-lived queue connection fake.
        command = tuple(str(part) for part in command)
        self.commands.append(command)
        return self.queue if command == FAKE_OWNER_COMMAND else self

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def abort(self) -> None:
        return None

    def dropped_notifications(self) -> int:
        return 0

    async def notifications(self) -> Any:
        return
        yield  # pragma: no cover  (an empty async iterator)


def _queue_process_base() -> type:
    from tests.test_codex_queue import FakeQueueProcessFactory

    return FakeQueueProcessFactory


class FakeCodexQueueCli(_queue_process_base()):  # type: ignore[misc]
    """The ``codex queue --thread T --message M`` subprocess, recorded;
    the reused factory appends each queued envelope to the app server's
    queue listing, as the real CLI does."""

    #: Admission is proven only for an item queued AFTER dispatch; the
    #: reused factory's default is a fixed 2026-08-28 stamp, so stamp the
    #: real wall clock instead (read at each call).
    @property  # type: ignore[override]
    def QUEUED_ITEM_CREATED_AT(self) -> str:
        return datetime.now(UTC).isoformat()

    async def __call__(self, *command: str, **kwargs: Any) -> Any:
        recorded = await super().__call__(*command, **kwargs)
        # The composition registers every spawned ``codex queue`` child in
        # the REAL durable process registry (which reads the live pid's
        # create time), so the stand-in is a real, harmless session leader
        # that stays alive until it is waited on -- never a fabricated pid
        # that a later reap could signal.
        child = await asyncio.create_subprocess_exec(
            "/bin/sh",
            "-c",
            f"cat >/dev/null; exit {recorded.returncode}",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        return _ExitOnWait(child)


class _ExitOnWait:
    """A real child that exits (stdin EOF) only once it is waited on."""

    def __init__(self, child: asyncio.subprocess.Process) -> None:
        self._child = child

    @property
    def pid(self) -> int:
        return self._child.pid

    @property
    def returncode(self) -> int | None:
        return self._child.returncode

    async def wait(self) -> int:
        if self._child.stdin is not None and not self._child.stdin.is_closing():
            self._child.stdin.close()
        return await self._child.wait()


@dataclass
class BoundaryFakes:
    """Every recording fake one scenario runs against."""

    keychain: FakeKeychain
    linear: FakeLinear
    linear_graphql: FakeLinearGraphQL
    github: FakeGitHub
    circleci: FakeCircleCi
    codex: FakeCodexAppServer
    codex_queue: FakeCodexQueueCli

    def reset(self, *, origin: Path | None = None) -> None:
        """Forget every recorded call and scripted state (a fresh run)."""

        self.keychain.reads.clear()
        self.linear.reads.clear()
        self.linear.statuses.clear()
        self.linear_graphql.__init__()  # type: ignore[misc]
        self.github.__init__(repository=self.github.repository, origin=origin)  # type: ignore[misc]
        self.circleci.__init__(origin=origin)  # type: ignore[misc]
        self.codex.__init__()  # type: ignore[misc]
        self.codex_queue.__init__(rpc=self.codex.queue)  # type: ignore[misc]

    def calls(self) -> dict[str, Any]:
        """The recorded external calls, for assertions and the artifact."""

        return {
            "keychain": list(self.keychain.reads),
            "linear": list(self.linear.reads),
            "linear_graphql": list(self.linear_graphql.operations),
            "github": [
                (method, path) for method, path, _query, _body in self.github.requests
            ],
            "circleci": [
                (method, path) for method, path, _query in self.circleci.calls
            ],
            "codex": list(self.codex.methods),
            "codex_owner": self.codex.queue.methods(),
            "codex_queue": len(self.codex_queue.calls),
        }


#: The fake desktop owner-control command (never executed: the
#: ``CodexRpcClient`` it would be handed to is the fake app server).
FAKE_OWNER_COMMAND = ("fake-codex", "app-server", "--owner-control")


def install(monkeypatch: pytest.MonkeyPatch) -> BoundaryFakes:
    """Install every boundary fake for one test; return the recorders."""

    import hermes_orchestrator.cli  # noqa: F401  (loads every composed module)
    from hermes_orchestrator import codex_desktop_ipc, codex_rpc, merge_flow
    from hermes_orchestrator.circleci import HttpxCircleCiTransport
    from hermes_orchestrator.github import HttpxGitHubTransport
    from hermes_orchestrator.keychain import Keychain
    from hermes_orchestrator.linear import LinearGraphQLTransport, LinearIssueReader

    codex = FakeCodexAppServer()
    fakes = BoundaryFakes(
        keychain=FakeKeychain(),
        linear=FakeLinear(),
        linear_graphql=FakeLinearGraphQL(),
        github=FakeGitHub(repository="owner/demo"),
        circleci=FakeCircleCi(),
        codex=codex,
        codex_queue=FakeCodexQueueCli(rpc=codex.queue),
    )
    replace_everywhere(
        monkeypatch, HttpxGitHubTransport, lambda token, **kwargs: fakes.github
    )
    replace_everywhere(
        monkeypatch, HttpxCircleCiTransport, lambda token, **kwargs: fakes.circleci
    )
    replace_everywhere(monkeypatch, Keychain, fakes.keychain)
    replace_everywhere(monkeypatch, LinearIssueReader, fakes.linear.reader)
    replace_everywhere(
        monkeypatch, LinearGraphQLTransport, fakes.linear_graphql.transport
    )
    # Codex: every App Server client the composition builds is the fake,
    # the desktop owner endpoint "exists" (so the queued-turn start has
    # its owner adapter) but is the same fake, and the desktop IPC socket
    # is never discovered -- a developer host's live Codex is never hit.
    replace_everywhere(
        monkeypatch,
        codex_rpc.CodexRpcClient,
        lambda command, **kw: fakes.codex.client(command, **kw),
    )
    replace_everywhere(
        monkeypatch,
        codex_rpc.owner_control_command,
        lambda *a, **kw: FAKE_OWNER_COMMAND,
    )
    replace_everywhere(
        monkeypatch, codex_desktop_ipc.desktop_ipc_socket, lambda *a, **kw: None
    )
    # ``build_merge_flow`` already takes the ``codex queue`` process
    # factory as a parameter; the CLI composes it with the default (a real
    # subprocess), so bind the fake through that existing parameter.
    real_build = merge_flow.build_merge_flow

    def build_with_fake_queue(*args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("queue_process_factory", fakes.codex_queue)
        return real_build(*args, **kwargs)

    replace_everywhere(monkeypatch, real_build, build_with_fake_queue)
    return fakes
