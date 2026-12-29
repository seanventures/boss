"""A worker whose step call lost the API re-asks under the SAME lease and joins the build (0b-A).

The build runs in the build-runner service, so an api container restart cuts the worker's
request but not the build. Raising the lost call as a retryable failure spent an attempt and
redelivered the job under a new lease. Now the worker waits for the API, re-asks with
X-Boss-Rejoin (join only, never start), and returns the build's own answer. When there is
nothing to join (the API ran it inline), the original error is handled exactly as before.
"""
from __future__ import annotations

import httpx
import pytest

from boss_worker import runner
from boss_worker.control_plane import ControlPlaneClient


def _client(handler) -> ControlPlaneClient:
    c = ControlPlaneClient.__new__(ControlPlaneClient)
    c._client = httpx.Client(base_url="http://api", transport=httpx.MockTransport(handler))
    c._lease_timeout = 5
    return c


def test_a_lost_step_is_rejoined_under_the_same_lease():
    seen: list[tuple[str, str, bytes]] = []
    health = iter([503, 200])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(next(health))
        seen.append((request.url.path, request.headers.get("x-boss-rejoin", ""),
                     request.content))
        if len(seen) == 1:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response",
                                            request=request)
        return httpx.Response(200, json={"status": "completed", "done": True})

    client = _client(handler)
    payload = {"run_id": "crun_1", "fencing_token": "lease-1", "job_id": "job_1"}
    result = runner.call_rejoining(client, client.run_code_task, payload, sleep=lambda _s: None)
    assert result == {"status": "completed", "done": True}
    assert [s[1] for s in seen] == ["", "1"]
    assert seen[0][2] == seen[1][2], "the re-ask must carry the same lease"


def test_nothing_to_join_keeps_the_old_handling():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200)
        if request.headers.get("x-boss-rejoin"):
            return httpx.Response(200, json={"rejoined": False, "status": "not_running"})
        raise httpx.ReadError("Connection reset by peer", request=request)

    client = _client(handler)
    with pytest.raises(httpx.ReadError):
        runner.call_rejoining(client, client.run_discovery,
                              {"run_id": "drun_1", "job_id": "j", "worker_id": "w",
                               "lease_token": "t"}, sleep=lambda _s: None)


def test_an_answer_is_never_retried():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(409, json={"detail": "lease lost"})

    client = _client(handler)
    with pytest.raises(httpx.HTTPStatusError):
        runner.call_rejoining(client, client.run_self_fix_build,
                              {"self_fix_id": "sf_1", "job_id": "j", "worker_id": "w",
                               "lease_token": "t"}, sleep=lambda _s: None)
    assert calls == ["/v1/self-fixes/sf_1/build"]


def test_every_long_kind_goes_through_the_rejoin():
    import inspect

    source = inspect.getsource(runner.execute_job)
    for call in ("client.run_code_task", "client.run_discovery", "client.run_self_fix_build",
                 "client.run_investigation"):
        assert f"call_rejoining(client, {call}" in source
