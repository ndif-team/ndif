"""A replica has one worker, however many times the pool hears of it.

The controller brings a parked (WARM) replica back under the id it had. A model
that kept trading its GPUs with another was evicted while a scale-up for it was
out. The evicted worker left and ``Processor.start`` began, and when the
controller answered, the scale-up and ``start`` each registered a ``Replica``
for the id that came back and each started a worker. Two requests then ran on
the one actor at a time. At the next eviction the second worker's exit took the
entry a new ``start`` had just registered out of the pool, and that ``start``
returned with the pool empty and the status at ``DEPLOYING``: nothing provisions
from there, and the model's requests waited until an operator stepped in.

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
    """A model actor that is parked until ``restored`` and serves after it.

    A request that reaches it while parked waits for ``evicted`` and comes back
    as ``CachedActorError``, the way one that was running at the eviction does.
    """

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

        # A serving model whose replica was just parked: its worker is inside
        # the request that the eviction cancels, and one more request waits.
        old = processor.replicas["r1"] = Replica(KEY, "r1", processor)
        processor.status = ProcessorStatus.READY
        old.start()
        await processor.enqueue(Request("running"))
        await until(lambda: old.busy)
        await processor.enqueue(Request("queued"))

        # The autoscaler asks for a replica; the controller is busy evicting.
        scale_up = asyncio.create_task(processor.scale_up(31.0))
        await settle()

        # The cancelled request comes back, the worker leaves, ``start`` begins.
        actor.evicted.set()
        await until(lambda: processor.status == ProcessorStatus.PROVISIONING)

        # The controller brings ``r1`` back and answers both callers.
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


def test_a_worker_leaving_takes_only_its_own_entry_out_of_the_pool(monkeypatch):
    """``start`` registers the replica that came back while the evicted worker is still on its way out."""

    async def scenario():
        actor = Actor()
        monkeypatch.setattr(replica_module, "model_handle", lambda model_key, replica_id: actor)

        class Pool:
            def __init__(self):
                self.queue = asyncio.Queue()
                self.replicas = {}
                self.successor = None

            async def enqueue(self, request, prepend=False):
                # The evicted worker hands its request back. Before it has
                # left, the same id is registered again.
                self.queue.put_nowait(request)
                self.successor = self.replicas["r1"] = Replica(KEY, "r1", self)

            def ensure_started(self) -> None:
                pass

            def mark_idle(self) -> None:
                pass

        pool = Pool()
        old = pool.replicas["r1"] = Replica(KEY, "r1", pool)
        pool.queue.put_nowait(Request("running"))
        old.start()
        worker = old.task
        actor.evicted.set()
        await asyncio.wait_for(worker, 5)

        assert pool.successor is not None and pool.replicas == {"r1": pool.successor}

    asyncio.run(scenario())
