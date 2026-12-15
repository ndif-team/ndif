"""A replica dispatches as many requests at once as its actor runs.

``Replica.wait`` reads the actor's ``capacity`` and the worker keeps that many
requests in flight. One is what every actor but the vLLM one answers, and then
the worker waits for each request before it takes the next.

Pure unit tests over fakes: no Redis, no Ray cluster.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("ray", reason="the replica imports the Ray provider")

from ray.exceptions import ActorUnavailableError

from ndif.common.providers.ray import CachedActorError
from ndif.services.ray.queue import replica as replica_module
from ndif.services.ray.queue.replica import Replica


class Request:
    def __init__(self, id: str):
        self.id, self.identity, self.email, self.tags = id, {}, None, set()
        self.responses = []

    async def arespond(self, status, description):
        self.responses.append(status)


class Actor:
    """Holds every request until ``release`` is set, or fails it with ``error``."""

    def __init__(self, capacity: int):
        self.release, self.error = asyncio.Event(), None
        self.ran, self.running, self.most_at_once = [], 0, 0
        self.run = SimpleNamespace(remote=self._run)
        self.capacity = SimpleNamespace(remote=self._capacity)
        self.__ray_ready__ = SimpleNamespace(remote=self._ready)
        self.limit = capacity

    async def _ready(self) -> None:
        pass

    async def _capacity(self) -> int:
        return self.limit

    async def _run(self, request) -> None:
        self.ran.append(request.id)
        self.running += 1
        self.most_at_once = max(self.most_at_once, self.running)
        try:
            await self.release.wait()
            if self.error is not None:
                raise self.error
        finally:
            self.running -= 1


class Pool:
    """What a Replica needs of its Processor."""

    def __init__(self):
        self.queue = asyncio.Queue()
        self.replicas = {}
        self.requeued = []
        self.started = 0

    def ensure_started(self) -> None:
        self.started += 1

    def mark_idle(self) -> None:
        pass

    async def reply(self) -> None:
        pass

    async def enqueue(self, request, prepend=False) -> None:
        self.requeued.append(request.id)
        self.queue.put_nowait(request)


async def until(condition) -> None:
    async def poll():
        while not condition():
            await asyncio.sleep(0)

    await asyncio.wait_for(poll(), 5)


async def serving(monkeypatch, capacity, requests):
    actor, pool = Actor(capacity), Pool()
    monkeypatch.setattr(replica_module, "model_handle", lambda model_key, replica_id: actor)
    replica = pool.replicas["r1"] = Replica("model", "r1", pool)
    for index in range(requests):
        pool.queue.put_nowait(Request(str(index)))
    await replica.wait()
    replica.start()
    return actor, pool, replica


@pytest.mark.parametrize("capacity", [1, 3])
def test_a_replica_keeps_its_actors_capacity_in_flight(monkeypatch, capacity):
    async def scenario():
        actor, pool, replica = await serving(monkeypatch, capacity, requests=7)
        await until(lambda: actor.running == capacity)
        for _ in range(20):
            await asyncio.sleep(0)

        # No more than that, and the rest are still in the queue.
        assert actor.most_at_once == capacity and pool.queue.qsize() == 7 - capacity
        assert len(replica.running) == capacity

        actor.release.set()
        await until(lambda: len(actor.ran) == 7 and not replica.running)
        assert actor.most_at_once == capacity

    asyncio.run(scenario())


def test_an_eviction_requeues_every_request_in_flight(monkeypatch):
    async def scenario():
        actor, pool, replica = await serving(monkeypatch, capacity=3, requests=3)
        await until(lambda: actor.running == 3)

        actor.error = CachedActorError("parked")
        actor.release.set()

        await until(lambda: len(pool.requeued) == 3)
        await until(lambda: "r1" not in pool.replicas)
        assert sorted(pool.requeued) == ["0", "1", "2"]
        assert replica.dropped and pool.started >= 1

    asyncio.run(scenario())


def test_nothing_is_sent_while_the_actor_restarts(monkeypatch):
    async def scenario():
        actor, pool, replica = await serving(monkeypatch, capacity=2, requests=2)
        await until(lambda: actor.running == 2)

        # Its restart is under way: `wait` polls until the gate opens.
        gate = asyncio.Event()

        async def restarting() -> None:
            await gate.wait()

        actor.__ray_ready__ = SimpleNamespace(remote=restarting)
        actor.error = ActorUnavailableError("restarting", None)
        actor.release.set()
        await until(lambda: replica.capacity == 0)

        pool.queue.put_nowait(Request("later"))
        for _ in range(20):
            await asyncio.sleep(0)
        assert "later" not in actor.ran

        actor.error = None
        gate.set()
        await until(lambda: "later" in actor.ran)
        assert replica.capacity == 2 and not replica.dropped

    asyncio.run(scenario())
