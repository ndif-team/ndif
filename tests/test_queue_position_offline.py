"""Queued requests are told their new position each time a replica takes one.

A request is told its position when it joins a model's queue. Unless that is
sent again as the line moves, its user reads the position they joined at until
the request is dispatched.

Pure unit tests over fakes: no Redis, no Ray cluster.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("ray", reason="the replica imports the Ray provider")

from ndif.common.schema import Status
from ndif.services.ray.queue import replica as replica_module
from ndif.services.ray.queue.processor import Processor, ProcessorStatus
from ndif.services.ray.queue.replica import Replica
from ndif.services.ray.queue.request_queue import RequestQueue


class Request:
    def __init__(self, id: str):
        self.id, self.api_key, self.email, self.tags = id, None, None, set()
        self.priority, self.enqueued_at = False, None
        self.responses = []

    async def arespond(self, status, description):
        self.responses.append((status, description))


class Actor:
    """A model actor that holds each request until the test lets it go."""

    def __init__(self):
        self.running = None
        self.gates = {}
        self.run = SimpleNamespace(remote=self._run)

    async def _run(self, request) -> None:
        self.running = request.id
        await self.gates.setdefault(request.id, asyncio.Event()).wait()

    def finish(self, request_id: str) -> None:
        self.gates[request_id].set()


class Pool:
    """What a Replica needs of its Processor, with the Processor's own ``reply``."""

    reply = Processor.reply

    def __init__(self):
        self.queue = RequestQueue()
        self.replicas = {}
        self.status = ProcessorStatus.READY

    def ensure_started(self) -> None:
        pass

    def mark_idle(self) -> None:
        pass


async def until(condition) -> None:
    async def poll():
        while not condition():
            await asyncio.sleep(0)

    await asyncio.wait_for(poll(), 5)


def test_the_requests_still_queued_are_told_their_new_position(monkeypatch):
    async def scenario():
        actor, pool = Actor(), Pool()
        monkeypatch.setattr(replica_module, "model_handle", lambda model_key, replica_id: actor)
        first, second, third = Request("first"), Request("second"), Request("third")
        for request in (first, second, third):
            pool.queue.put(request)
        replica = pool.replicas["r1"] = Replica("model", "r1", pool)
        replica.start()

        await until(lambda: actor.running == "first")
        # The request that was taken is dispatched, not given a position.
        assert first.responses[0][0] == Status.DISPATCHED
        assert second.responses == [(Status.QUEUED, "Moved to position 1 in Queue.")]
        assert third.responses == [(Status.QUEUED, "Moved to position 2 in Queue.")]

        actor.finish("first")
        await until(lambda: actor.running == "second")
        assert third.responses[-1] == (Status.QUEUED, "Moved to position 1 in Queue.")

    asyncio.run(scenario())
