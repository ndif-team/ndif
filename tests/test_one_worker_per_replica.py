"""A replica has one worker, however many times the pool hears of it.

A parked (WARM) replica comes back under the id it had. A scale-up and
``Processor.start`` that were both waiting on the controller each registered a
``Replica`` for it and each started a worker: two requests ran on one actor at
once, and a later eviction left the processor at ``DEPLOYING`` with an empty pool.

Pure unit tests over fakes: no Redis, no Ray cluster.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("ray", reason="the queue imports the Ray provider")

from ndif.common.providers.ray import CachedActorError
from ndif.common.schema.controller import DeployResponse, ModelDeployResult
from ndif.services.ray.queue import processor as processor_module
from ndif.services.ray.queue import replica as replica_module
from ndif.services.ray.queue.processor import Processor, ProcessorStatus
from ndif.services.ray.queue.replica import Replica

KEY = "model"


class Request:
    def __init__(self, id: str):
        self.id, self.api_key, self.email, self.tags = id, None, None, set()
        self.priority, self.enqueued_at, self.replica_id = False, None, None
        self.responses = []

    async def arespond(self, status, description):
        self.responses.append((status, description))


class Actor:
    """Parked until ``restored``: a request waits for ``evicted``, then fails."""

    def __init__(self):
        self.evicted, self.restored = asyncio.Event(), False
        self.ran, self.running, self.most_at_once = [], 0, 0
        self.run = SimpleNamespace(remote=self._run)
        self.__ray_ready__ = SimpleNamespace(remote=self._ready)

    async def _ready(self) -> None:
        pass

    async def _run(self, request) -> None:
        if not self.restored:
            await self.evicted.wait()
            raise CachedActorError("parked")
        self.running += 1
        self.most_at_once = max(self.most_at_once, self.running)
        for _ in range(5):
            await asyncio.sleep(0)
        self.running -= 1
        self.ran.append(request.id)


class Controller:
    """Answers ``scale`` and ``get_deployment`` when told to, with replica ``r1``."""

    def __init__(self, actor: Actor):
        self.actor = actor
        self.answer = {"scale": asyncio.Event(), "get_deployment": asyncio.Event()}
        self.scale = SimpleNamespace(remote=self._scale)
        self.get_deployment = SimpleNamespace(remote=self._get_deployment)

    async def _scale(self, model_key, n, config):
        await self.answer["scale"].wait()
        self.actor.restored = True
        return DeployResponse(results={model_key: ModelDeployResult(replicas=["r1"])})

    async def _get_deployment(self, model_key):
        await self.answer["get_deployment"].wait()
        self.actor.restored = True
        return SimpleNamespace(replicas=[SimpleNamespace(replica_id="r1")])


async def until(condition) -> None:
    async def poll():
        while not condition():
            await asyncio.sleep(0)

    await asyncio.wait_for(poll(), 5)


async def settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.mark.parametrize("first", ["scale", "get_deployment"])
def test_a_replica_that_returns_under_its_old_id_gets_one_worker(monkeypatch, first):
    """The scale-up and ``start`` both learn of ``r1``, in either order."""
    started = []
    start = Replica.start
    monkeypatch.setattr(Replica, "start", lambda self: (started.append(self), start(self))[1])

    async def scenario():
        actor = Actor()
        controller = Controller(actor)
        monkeypatch.setattr(processor_module, "controller_handle", lambda: controller)
        monkeypatch.setattr(replica_module, "controller_handle", lambda: controller)
        monkeypatch.setattr(replica_module, "model_handle", lambda model_key, replica_id: actor)

        processor = Processor(KEY)

        async def reply(*args, **kwargs):
            pass

        processor.reply = reply

        # A replica that was just parked, with one request running and one queued.
        old = processor.replicas["r1"] = Replica(KEY, "r1", processor)
        processor.status = ProcessorStatus.READY
        old.start()
        await processor.enqueue(Request("running"))
        await until(lambda: old.busy)
        await processor.enqueue(Request("queued"))

        # The autoscaler asks for a replica; the controller has not answered.
        scale_up = asyncio.create_task(processor.scale_up(31.0))
        await settle()

        # The worker leaves and ``start`` begins.
        actor.evicted.set()
        await until(lambda: processor.status == ProcessorStatus.PROVISIONING)

        # The controller brings ``r1`` back and answers both.
        second = "get_deployment" if first == "scale" else "scale"
        controller.answer[first].set()
        await settle()
        controller.answer[second].set()
        await scale_up
        await until(lambda: sorted(actor.ran) == ["queued", "running"])
        await settle()

        assert len(started) == 2, "the old worker, and one for the replica that came back"
        assert actor.most_at_once == 1, "two requests ran on one replica at once"
        assert list(processor.replicas) == ["r1"] and not processor.replicas["r1"].dropped
        assert processor.status == ProcessorStatus.READY

        processor.status = ProcessorStatus.CANCELLED
        processor.autoscaling_task.cancel()
        processor.replicas["r1"].task.cancel()

    asyncio.run(scenario())


def test_a_worker_leaving_takes_only_its_own_entry_out_of_the_pool():
    """The id is registered again before the worker has left."""

    async def scenario():
        pool = SimpleNamespace(
            queue=asyncio.Queue(), replicas={}, ensure_started=lambda: None, mark_idle=lambda: None
        )
        old = pool.replicas["r1"] = Replica(KEY, "r1", pool)
        old.start()
        await asyncio.sleep(0)
        successor = pool.replicas["r1"] = Replica(KEY, "r1", pool)
        old.task.cancel()
        await asyncio.wait([old.task])

        assert pool.replicas == {"r1": successor}

    asyncio.run(scenario())
