"""Which failures make a model actor restart itself.

A CUDA error that ends the process's CUDA context fails every later request on
that replica, and the replica fails them in milliseconds, so it takes requests
off the queue faster than the healthy ones. Every later CUDA call fails too,
including the `synchronize` in `cleanup`, whatever the error's text and however
the block re-raised it. Here that is simulated with a `synchronize` that raises.

Pure unit tests over fakes: no Ray cluster, no GPU, no model.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("ray", reason="the model actor is a Ray actor")
pytest.importorskip("nnsight", reason="the model actor wraps an nnsight model")

import torch

from ndif.services.ray.deployments.modeling import base


class Request:
    id, api_key, email, session_id, env, compress = "r", None, None, None, {}, False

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
    actor.kill_reason = actor.execution_ident = None
    actor.busy = asyncio.Lock()
    actor.model = SimpleNamespace(
        _remoteable_set_env=lambda env: None,
        interleaver=SimpleNamespace(cancel=lambda: None),
    )
    actor.execute = fail
    restarts = []
    actor.restart = lambda: restarts.append(True)

    asyncio.run(actor.run(Request()))

    assert restarts == [True]


def test_a_restart_sends_the_telemetry_before_the_kill(monkeypatch):
    """`ray.kill` skips atexit handlers, where the sinks would otherwise flush."""
    from ndif.common.providers.influx import InfluxProvider
    from ndif.common.providers.loki import LokiProvider

    calls = []
    monkeypatch.setattr(InfluxProvider, "disconnect", lambda: calls.append("influx"))
    monkeypatch.setattr(LokiProvider, "disconnect", lambda: calls.append("loki"))
    monkeypatch.setattr(base.ray, "kill", lambda *args, **kwargs: calls.append("kill"))
    actor = object.__new__(base.BaseModelDeployment)
    actor.model_key = "m"
    actor.runtime_context = SimpleNamespace(current_actor=None)

    actor.restart()

    assert sorted(calls[:-1]) == ["influx", "loki"] and calls[-1] == "kill"
