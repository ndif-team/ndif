"""Queued requests are told their new position each time a replica takes one,
and a request an evicted replica hands back is told it will run again.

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
    """A model actor that takes a request and never finishes it."""

    def __init__(self):
        self.took = asyncio.Event()
        self.run = SimpleNamespace(remote=self._run)

    async def _run(self, request) -> None:
        self.took.set()
        await asyncio.Event().wait()


class Pool:
    """What a Replica needs of its Processor, with the Processor's own ``reply``."""

    reply = Processor.reply
    enqueue = Processor.enqueue
    model_key = "model"

    def __init__(self):
        self.queue = RequestQueue()
        self.replicas = {}
        self.status = ProcessorStatus.READY

    def ensure_started(self) -> None:
        pass


def test_the_requests_still_queued_are_told_their_new_position(monkeypatch):
    async def scenario():
        actor, pool = Actor(), Pool()
        monkeypatch.setattr(replica_module, "model_handle", lambda model_key, replica_id: actor)
        first, second, third = Request("first"), Request("second"), Request("third")
        for request in (first, second, third):
            pool.queue.put(request)
        replica = pool.replicas["r1"] = Replica("model", "r1", pool)
        replica.start()

        await asyncio.wait_for(actor.took.wait(), 5)
        assert second.responses == [(Status.QUEUED, "Moved to position 1 in Queue.")]
        assert third.responses == [(Status.QUEUED, "Moved to position 2 in Queue.")]

    asyncio.run(scenario())


def test_a_request_an_evicted_replica_hands_back_is_told_it_will_run_again(monkeypatch):
    from ndif.common.providers.ray import CachedActorError

    async def parked(request):
        raise CachedActorError("cached mid-execution")

    async def scenario():
        actor, pool = SimpleNamespace(run=SimpleNamespace(remote=parked)), Pool()
        monkeypatch.setattr(replica_module, "model_handle", lambda model_key, replica_id: actor)
        request = Request("evicted")

        await Replica("model", "r1", pool).dispatch(request)

        assert request.responses[-1] == (
            Status.QUEUED,
            "Your job was interrupted and re-queued at position 1. "
            "It will run again from the start.",
        )

    asyncio.run(scenario())
