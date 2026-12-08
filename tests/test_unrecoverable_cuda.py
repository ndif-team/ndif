"""A broken CUDA context, simulated by a failing `synchronize`, restarts the replica;
a block that fails on weights parked under it is re-queued."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("ray", reason="the model actor is a Ray actor")
pytest.importorskip("nnsight", reason="the model actor wraps an nnsight model")

import torch
from nnsight.schema.response import Status

from ndif.common.providers.ray import CachedActorError
from ndif.services.ray.deployments.modeling import base


class Request:
    id, identity, env = "r", {}, {}

    def respond(self, status, description="", **kwargs):
        pass


def test_a_broken_cuda_context_restarts_the_replica(monkeypatch):
    def fail(*args):
        raise torch.AcceleratorError("CUDA error: misaligned address")

    monkeypatch.setattr(torch.cuda, "synchronize", fail)
    monkeypatch.setattr(base, "gpu_baselines", lambda gpu_mem_bytes_by_id: {})
    actor = object.__new__(base.BaseModelDeployment)
    actor.model_key, actor.replica_id, actor.execution_timeout = "m", "r0", None
    actor.gpu_mem_bytes_by_id, actor.cached = {0: 1}, False
    actor.kill_switch = asyncio.Event()
    actor.model = SimpleNamespace(
        _remoteable_set_env=lambda env: None,
        interleaver=SimpleNamespace(cancel=lambda: None),
        _module=torch.nn.Module(),
    )
    actor.execute = fail
    restarts = []
    actor.restart = lambda: restarts.append(True)

    asyncio.run(actor.run(Request()))

    assert restarts == [True]


def test_a_block_that_fails_on_parked_weights_is_requeued():
    error = RuntimeError("Expected all tensors to be on the same device")

    def fail(request):
        actor.cached = True  # to_cache moved the weights to CPU meanwhile
        raise error

    actor = object.__new__(base.BaseModelDeployment)
    actor.model_key, actor.replica_id, actor.execution_timeout = "m", "r0", None
    actor.gpu_mem_bytes_by_id, actor.cached = {}, False
    actor.kill_switch = asyncio.Event()
    actor.model = SimpleNamespace(
        _remoteable_set_env=lambda env: None,
        interleaver=SimpleNamespace(cancel=lambda: None),
        _module=torch.nn.Module(),
    )
    actor.execute = fail
    statuses = []
    request = SimpleNamespace(
        id="r", identity={}, env={},
        respond=lambda status, *args, **kwargs: statuses.append(status),
    )

    with pytest.raises(CachedActorError) as requeued:
        asyncio.run(actor.run(request))

    assert requeued.value.__cause__ is error
    assert statuses == [Status.RUNNING]
