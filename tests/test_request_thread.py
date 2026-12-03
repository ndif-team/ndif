"""A request's thread on the model actor, from ``run`` to the next request.

``BaseModelDeployment.run`` as it is, on an actor built without its
``__init__`` (which loads a model and needs Ray's cluster). Each block sits in
``time.sleep``, a call the injected ``SystemExit`` cannot interrupt. No model,
no GPU, no server.
"""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("ray", reason="the model actor is a Ray actor")
pytest.importorskip("nnsight", reason="the model actor wraps an nnsight model")

from ndif.services.ray.deployments.modeling.base import BaseModelDeployment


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


def test_parking_moves_the_weights_once_the_request_has_left_the_model(monkeypatch):
    import torch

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
