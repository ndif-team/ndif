"""A request's thread on the model actor, from ``run`` to the next request.

``BaseModelDeployment.run``, ``cancel`` and ``to_cache`` as they are, on an
actor built without its ``__init__`` (which loads a model and needs Ray's
cluster). Each block sits in ``time.sleep``, a call the injected ``SystemExit``
cannot interrupt. No model, no GPU, no server.
"""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("ray", reason="the model actor is a Ray actor")
pytest.importorskip("nnsight", reason="the model actor wraps an nnsight model")

import torch
from nnsight.schema.response import Status

from ndif.common.providers.ray import CachedActorError
from ndif.services.ray.deployments.modeling.base import (
    KILL_REASON_PREEMPTED,
    BaseModelDeployment,
)


def actor(block, timeout=None):
    """An actor whose every request runs ``block``."""
    deployment = object.__new__(BaseModelDeployment)
    deployment.model_key, deployment.replica_id = "m", None
    deployment.execution_timeout = timeout
    deployment.gpu_mem_bytes_by_id = {}
    deployment.cached = False
    deployment.kill_switch = asyncio.Event()
    deployment.kill_reason = None
    deployment.execution_ident = None
    deployment.busy = asyncio.Lock()
    deployment.model = SimpleNamespace(
        _remoteable_set_env=lambda env: None,
        interleaver=SimpleNamespace(cancel=lambda: None),
    )
    deployment.execute = lambda request: (block(), (b"", None))[1]
    return deployment


def request(id, statuses=None):
    """A request that records the status of each response in ``statuses``."""
    statuses = [] if statuses is None else statuses
    return SimpleNamespace(
        id=id,
        env={},
        compress=False,
        session_id="s",
        api_key=None,
        email=None,
        respond=lambda status, text="", **_: statuses.append(status),
    )


def running(id):
    return [t for t in threading.enumerate() if t.name == f"execute-{id}"]


def test_a_timed_out_block_has_left_the_model_when_run_returns():
    # Unwinding later, it would clear the interleaver the next request is using.
    deployment = actor(lambda: time.sleep(1.0), timeout=0.2)

    asyncio.run(deployment.run(request("timed-out")))

    assert running("timed-out") == []


def test_a_block_that_does_not_leave_restarts_the_replica():
    deployment = actor(lambda: time.sleep(1.0), timeout=0.1)
    deployment.THREAD_EXIT_SECONDS = 0.1
    restarts = []
    deployment.restart = lambda: restarts.append(True)

    asyncio.run(deployment.run(request("stuck")))

    assert restarts == [True]


def test_a_response_that_cannot_be_published_leaves_the_actor_free():
    deployment = actor(lambda: None)
    unpublished = request("unpublished")

    def respond(status, text="", **_):
        raise ConnectionError("Redis is unreachable")

    unpublished.respond = respond

    with pytest.raises(ConnectionError):
        asyncio.run(deployment.run(unpublished))

    assert not deployment.busy.locked()


def cancelled(id, *reasons):
    """What a request and its replica went through when it was cancelled once
    per reason while the actor was still applying its env, before its block had
    begun. The block stops only when it is interrupted."""
    deployment = actor(lambda: [time.sleep(0.01) for _ in range(500)])
    deployment.model._remoteable_set_env = lambda env: time.sleep(0.3)
    deployment.THREAD_EXIT_SECONDS = 1.0
    statuses = []
    deployment.restart = lambda: statuses.append("restarted")

    async def scenario():
        run = asyncio.create_task(deployment.run(request(id, statuses)))
        await asyncio.sleep(0.1)
        for reason in reasons:
            await deployment.cancel(reason)
        try:
            await run
        except CachedActorError:
            statuses.append("re-queued")

    asyncio.run(scenario())
    return statuses


def test_a_cancel_before_the_block_has_begun_stops_it():
    assert cancelled("early", None) == [Status.RUNNING, Status.ERROR]


def test_a_preempt_after_a_cancel_does_not_re_queue_the_request():
    # Its user has already been told it was cancelled.
    assert cancelled("both", None, KILL_REASON_PREEMPTED) == [
        Status.RUNNING,
        Status.ERROR,
    ]


def test_parking_moves_the_weights_once_the_request_has_left_the_model(monkeypatch):
    monkeypatch.setattr(torch.cuda, "synchronize", lambda *args: None)
    deployment = actor(lambda: time.sleep(1.0))
    moved_with = []
    deployment.model._module = SimpleNamespace(
        to=lambda device: moved_with.append(running("parked"))
    )

    async def scenario():
        run = asyncio.create_task(deployment.run(request("parked")))
        await asyncio.sleep(0.2)
        await deployment.to_cache()
        await asyncio.gather(run, return_exceptions=True)

    asyncio.run(scenario())

    assert moved_with == [[]]
