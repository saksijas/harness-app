"""Every outbound HTTP client carries an explicit, non-default timeout.

httpx applies ``Timeout(5.0)`` when none is given. On 2026-09-20 that
default killed three of three GitHub merge calls client-side while GitHub
went on to complete the merges, latching the merge effect as "unknown
outcome". These tests build each transport's OWN client (no injected
client) and read the timeout the real request would run under.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from hermes_orchestrator import circleci, github, linear

HTTPX_DEFAULT = httpx.Timeout(5.0)


class _Captured(Exception):
    """Stops the request after the client was built."""


def _capture_sync_client(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Client]:
    built: list[httpx.Client] = []
    real_init = httpx.Client.__init__

    def init(self: httpx.Client, *args: Any, **kwargs: Any) -> None:
        real_init(self, *args, **kwargs)
        built.append(self)

    def request(self: httpx.Client, *args: Any, **kwargs: Any) -> httpx.Response:
        raise _Captured

    monkeypatch.setattr(httpx.Client, "__init__", init)
    monkeypatch.setattr(httpx.Client, "request", request)
    return built


def test_the_github_transport_builds_its_client_with_a_long_read_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = _capture_sync_client(monkeypatch)
    transport = github.HttpxGitHubTransport("fake-token")

    with pytest.raises(_Captured):
        transport.request("PUT", "/repos/owner/demo/pulls/1/merge", body={})

    assert len(built) == 1
    timeout = built[0].timeout
    assert timeout == github.GITHUB_HTTP_TIMEOUT
    assert timeout != HTTPX_DEFAULT
    # The merge PUT is the slow call: its answer must be allowed to arrive.
    assert timeout.read is not None and timeout.read >= 120.0
    assert timeout.connect is not None and timeout.connect <= 30.0


def test_the_github_timeout_is_overridable_per_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = _capture_sync_client(monkeypatch)
    custom = httpx.Timeout(connect=1.0, read=2.0, write=3.0, pool=4.0)
    transport = github.HttpxGitHubTransport("fake-token", timeout=custom)

    with pytest.raises(_Captured):
        transport.request("GET", "/rate_limit")

    assert built[0].timeout == custom


def test_the_circleci_transport_builds_its_client_with_its_explicit_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = _capture_sync_client(monkeypatch)
    transport = circleci.HttpxCircleCiTransport("fake-token")

    with pytest.raises(_Captured):
        transport.request("GET", "/me")

    assert built[0].timeout != HTTPX_DEFAULT
    assert built[0].timeout.read == 10.0


def test_the_linear_graphql_client_is_built_with_an_explicit_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[httpx.AsyncClient] = []
    real_init = httpx.AsyncClient.__init__

    def init(self: httpx.AsyncClient, *args: Any, **kwargs: Any) -> None:
        real_init(self, *args, **kwargs)
        built.append(self)

    async def post(self: httpx.AsyncClient, *args: Any, **kwargs: Any) -> Any:
        raise _Captured

    monkeypatch.setattr(httpx.AsyncClient, "__init__", init)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    client = linear.LinearGraphQLTransport("fake-token")

    with pytest.raises(_Captured):
        asyncio.run(client.execute("Probe", "query Probe { viewer { id } }", {}))

    assert len(built) == 1
    assert built[0].timeout == linear.LINEAR_HTTP_TIMEOUT
    assert built[0].timeout != HTTPX_DEFAULT
