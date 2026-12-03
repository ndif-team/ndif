"""What the model actor sends the client for a request that does not complete.

``BaseModelDeployment.run`` driven with a stand-in ``execute``: no Redis, no Ray
cluster, no model.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("ray", reason="the model actor is a Ray actor")
pytest.importorskip("nnsight", reason="the model actor wraps an nnsight model")

from ndif.common.schema import Status
from ndif.services.ray.deployments.modeling.base import BaseModelDeployment


class Request:
    id, api_key, email, env, session_id, compress = "r", None, None, {}, None, False

    def __init__(self):
        self.responses = []

    def respond(self, status, description="", **kwargs):
        self.responses.append((status, description))


def actor_with(execute) -> BaseModelDeployment:
    """A model actor built without its ``__init__``, running ``execute``."""
    actor = object.__new__(BaseModelDeployment)
    actor.model_key, actor.replica_id, actor.execution_timeout = "m", None, None
    actor.gpu_mem_bytes_by_id, actor.cached = {}, False
    actor.kill_reason = actor.execution_ident = None
    actor.kill_switch = asyncio.Event()
    actor.model = SimpleNamespace(
        _remoteable_set_env=lambda env: None,
        interleaver=SimpleNamespace(cancel=lambda: None),
    )
    actor.execute = execute
    return actor


def test_a_cancelled_request_is_told_an_operator_cancelled_it():
    threads = []

    def execute(request):
        threads.append(threading.current_thread())
        actor.execution_ident = threading.get_ident()
        while True:
            time.sleep(0.01)

    actor, request = actor_with(execute), Request()

    async def scenario():
        run = asyncio.create_task(actor.run(request))
        while actor.execution_ident is None:
            await asyncio.sleep(0.01)
        await actor.cancel()
        await run
        # The interrupted thread reports back to this loop as it ends.
        await asyncio.to_thread(threads[0].join, 5)

    asyncio.run(scenario())

    assert request.responses == [
        (Status.RUNNING, "Your job has started running."),
        (Status.ERROR, "Request cancelled by operator."),
    ]


def test_a_result_the_store_cannot_take_is_a_sentence_and_the_log_keeps_why(
    monkeypatch, caplog
):
    from ndif.common.providers.objectstore import ObjectStoreProvider

    failure = ConnectionError("Could not connect to http://10.0.0.1:9000/ndif-results")

    def put(key, data):
        raise failure

    monkeypatch.setattr(ObjectStoreProvider, "put", put)
    actor, request = actor_with(lambda request: (b"result", 1.0)), Request()

    with caplog.at_level(logging.ERROR, logger="ndif.modeling"):
        asyncio.run(actor.run(request))

    assert request.responses[-1] == (
        Status.ERROR,
        "Your job finished, but the server could not store its result. Try again.",
    )
    assert caplog.records[-1].exc_info[1].__cause__ is failure
