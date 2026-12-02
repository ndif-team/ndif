"""Telemetry takes who it is about from the fields bound around it.

``telemetry.bind`` names a request and its replica once, and every ``ndif`` log
line and metric point emitted inside the block carries them.

Pure unit tests over fakes: no Redis, no Ray cluster, no model.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import sys
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("ray", reason="the queue and the model actor import Ray")

from ndif.common import metrics
from ndif.common.logging_setup import configure_console
from ndif.common.schema import Status
from ndif.common.schema.request import BackendRequestModel
from ndif.common.telemetry import bind, bound, event

REPLICA = "abc12"


@pytest.fixture
def written(monkeypatch):
    """Every point handed to Influx, as (measurement, tags, fields)."""
    points = []
    monkeypatch.setattr(metrics.InfluxProvider, "write", lambda *point: points.append(point))
    return points


def test_bound_fields_are_on_log_lines_and_points_until_the_block_ends(written, capsys):
    configure_console("ndif-bound")
    log = logging.getLogger("ndif-bound")

    with bind(model_key="m", request_id="r"), bind(replica_id=REPLICA):
        log.warning("plain")
        event(log, "its own wins", request_id="mine")
        metrics.ExecutionTimeMetric.update(exec_ms=1.0)
    log.warning("outside")
    metrics.ExecutionTimeMetric.update(exec_ms=1.0)

    plain, own, outside = capsys.readouterr().out.splitlines()
    assert f"plain model_key=m request_id=r replica_id={REPLICA} (" in plain
    assert f"its own wins request_id=mine model_key=m replica_id={REPLICA} (" in own
    assert "outside (" in outside
    inside, after = [(tags, {k: v for k, v in fields.items() if v is not None}) for _, tags, fields in written]
    assert inside == (
        {"model_key": "m", "status": "completed"},
        {"request_id": "r", "replica_id": REPLICA, "exec_ms": 1.0},
    )
    assert after == ({"status": "completed"}, {"exec_ms": 1.0})


def test_a_request_names_itself_and_takes_its_replica_from_the_block(written):
    request = BackendRequestModel(model_key="m", api_key="k", email="e")

    request._advance_status(Status.RECEIVED)
    request._advance_status(Status.QUEUED)
    with bind(replica_id=REPLICA):
        request._advance_status(Status.DISPATCHED)

    who = {"model_key": "m", "api_key": "k", "email": "e"}
    assert [(tags, fields.get("request_id"), fields.get("replica_id")) for _, tags, fields in written] == [
        ({**who, "status": "RECEIVED"}, request.id, None),
        ({**who, "status": "QUEUED"}, request.id, REPLICA),
    ]


def test_the_api_names_the_request_on_its_ingress_points(monkeypatch, written):
    pytest.importorskip("boto3", reason="the API imports the object store provider")
    from fastapi.testclient import TestClient

    from ndif.services.api import app as api
    from ndif.services.api import versioning

    class Redis:
        async def get(self, key):
            return {"ray:connected": "1"}.get(key)

        async def lpush(self, key, value):
            pass

    monkeypatch.setattr(api.RedisProvider, "async_client", Redis(), raising=False)
    monkeypatch.setattr(api.RedisProvider, "async_bytes_client", Redis(), raising=False)
    monkeypatch.setattr(versioning, "MIN_NNSIGHT_VERSION", "0.8.0")

    response = TestClient(api.app).post(
        "/request",
        data={"data": BackendRequestModel(model_key="m", email="e").model_dump_json()},
        files={"blob": b"blob"},
        headers={"nnsight-version": "0.8.0", "ndif-timestamp": str(time.time() - 1)},
    )

    assert response.status_code == 200
    assert [(measurement, tags["model_key"], tags["email"], "request_id" in fields) for measurement, tags, fields in written] == [
        ("status_time", "m", "e", True),
        ("request_size", "m", "e", True),
    ]


def test_a_replica_binds_itself_and_the_request_around_a_dispatch(monkeypatch):
    from ndif.services.ray.queue import replica as replica_module

    seen = []

    class Request:
        id, email, tags, identity = "r", None, set(), {"request_id": "r"}

        async def arespond(self, status, description):
            seen.append(bound())

    async def reply():
        seen.append(bound())

    async def run(request):
        replica.task = None  # the worker stops after this request

    actor = SimpleNamespace(run=SimpleNamespace(remote=run))
    monkeypatch.setattr(replica_module, "model_handle", lambda model_key, replica_id: actor)
    pool = SimpleNamespace(queue=asyncio.Queue(), replicas={}, reply=reply, mark_idle=lambda: None)
    replica = replica_module.Replica("m", REPLICA, pool)

    async def scenario():
        pool.queue.put_nowait(Request())
        replica.task = asyncio.get_running_loop().create_future()
        await replica.worker()

    asyncio.run(scenario())

    assert seen == [{}, {"replica_id": REPLICA, "request_id": "r"}]


@pytest.mark.parametrize("stop", ["kill", "cancel"])
def test_a_request_stopped_on_a_replica_is_errored_under_it(monkeypatch, stop):
    from ndif.services.ray.queue import replica as replica_module

    seen = []

    class Request:
        id = "r"

        async def arespond(self, status, description):
            seen.append(bound())

    monkeypatch.setattr(replica_module, "model_handle", lambda model_key, replica_id: None)
    replica = replica_module.Replica("m", REPLICA, SimpleNamespace(queue=None))
    replica.current_request = Request()

    asyncio.run(getattr(replica, stop)("stopped"))

    assert seen == [{"replica_id": REPLICA}]


def test_provisioning_started_under_a_dispatch_does_not_keep_its_fields():
    from ndif.services.ray.queue.processor import Processor

    async def scenario():
        processor, seen = Processor("m"), []
        processor.autoscaling_task.cancel()

        async def start():
            seen.append(bound())

        processor.start = start
        with bind(replica_id=REPLICA):
            processor.ensure_started()
        await asyncio.sleep(0)
        return seen

    assert asyncio.run(scenario()) == [{}]


def test_the_actor_loads_under_its_model_and_replica(monkeypatch):
    from ndif.services.ray.deployments.modeling import base

    seen = []

    class Actor(base.BaseModelDeployment):
        def load_from_disk(self):
            seen.append(bound())

    loki = SimpleNamespace(LokiProvider=SimpleNamespace(connect=lambda: None))
    monkeypatch.setitem(sys.modules, "ndif.common.providers.loki", loki)
    monkeypatch.setattr(base.ray, "get_runtime_context", lambda: None)

    Actor("m", replica_id=REPLICA)
    gc.unfreeze()

    assert seen == [{"model_key": "m", "replica_id": REPLICA}]


def test_the_actor_runs_a_request_under_its_replica_and_the_request(written):
    from ndif.services.ray.deployments.modeling.base import BaseModelDeployment

    def unloadable(env):
        raise ValueError("no such adapter")

    actor = object.__new__(BaseModelDeployment)
    actor.model_key, actor.replica_id, actor.cached = "m", REPLICA, False
    actor.gpu_mem_bytes_by_id, actor.kill_switch = {}, asyncio.Event()
    actor.model = SimpleNamespace(
        _remoteable_set_env=unloadable, interleaver=SimpleNamespace(cancel=lambda: None)
    )
    seen = []
    request = SimpleNamespace(
        id="r",
        env={},
        identity={"model_key": "m", "request_id": "r"},
        respond=lambda status, *args, **kwargs: seen.append((status, bound())),
    )

    asyncio.run(actor.run(request))

    who = {"model_key": "m", "request_id": "r", "replica_id": REPLICA}
    assert seen == [(Status.RUNNING, who), (Status.ERROR, who)]
    ((measurement, tags, fields),) = written
    assert (measurement, tags, fields["request_id"], fields["replica_id"]) == (
        "execution_time", {"model_key": "m", "status": "error"}, "r", REPLICA,
    )


def test_the_execution_thread_keeps_what_was_bound():
    from ndif.services.ray.deployments.modeling.util import run_on_own_thread

    async def scenario():
        with bind(request_id="r"):
            return await run_on_own_thread(bound, name="execute")

    assert asyncio.run(scenario()) == {"request_id": "r"}
