"""The vLLM actor's own handling of requests that run at once.

Runs without vLLM: what is tested is the part of the actor that keeps
concurrent requests apart, driven with a plain nnsight model.
"""

from __future__ import annotations

import asyncio
import linecache
from types import SimpleNamespace

import pytest
import torch

pytest.importorskip("ray", reason="the actor module imports Ray")

import nnsight
from nnsight.schema.request import RequestModel
from nnsight.tracing.backend import Backend
from nnsight.tracing.globals import BLOCKS, SOURCES

from ndif.common.schema.controller import DeploymentConfig
from ndif.services.ray.deployments.controller.cluster.cluster import Cluster
from ndif.services.ray.deployments.modeling.nns import execute_traced_block
from ndif.services.ray.vllm.model import VLLMModelDeployment

FILE = "/home/someone/experiment.py"
BLOCK = (
    "with model.trace(backend=backend) as tracer:\n"
    "    with tracer.invoke(torch.ones(1, 4)):\n"
    "        out = (model.output * 0 + VALUE).save()\n"
)


@pytest.fixture
def model():
    return nnsight.NNsight(torch.nn.Linear(4, 4))


def payload(model, value: int) -> bytes:
    """What a client sends for ``BLOCK``, written in a file named ``FILE``."""
    source = BLOCK.replace("VALUE", str(value))
    linecache.cache[FILE] = (len(source), None, source.splitlines(keepends=True), FILE)
    SOURCES.pop(FILE, None)
    for key in [key for key in BLOCKS if key[0] == FILE]:
        del BLOCKS[key]
    sent = {}

    class Capture(Backend):
        def __call__(self, tracer):
            sent["payload"] = RequestModel.serialize(tracer)

    exec(compile(source, FILE, "exec"), {"model": model, "backend": Capture(), "torch": torch})
    return sent["payload"]


def flight(model=None) -> VLLMModelDeployment:
    """A request's copy of the actor, as ``run`` makes one."""
    actor = VLLMModelDeployment.__new__(VLLMModelDeployment)
    actor.model = model or SimpleNamespace(vllm_entrypoint=SimpleNamespace(errored=False))
    actor.kill_switch, actor.kill_reason, actor.execution_ident = asyncio.Event(), None, 1
    return actor


def persistent(model) -> dict:
    objects = {"Interleaver": model.interleaver}
    objects.update({f"Module:{envoy.path}": envoy._module for envoy in model.modules()})
    return objects


def test_two_requests_from_one_file_each_run_their_own_block(model):
    first, second = flight(), flight()
    one = first.deserialize(payload(model, 1), persistent(model))
    two = second.deserialize(payload(model, 2), persistent(model))

    # Run after both are read: each still finds its own nested block.
    assert execute_traced_block(one, torch.float32)["out"].unique().tolist() == [1.0]
    assert execute_traced_block(two, torch.float32)["out"].unique().tolist() == [2.0]

    # A request's cleanup takes its own entries and leaves the other's.
    first.cleanup()
    assert not any(name.endswith(first.block) for name in linecache.cache)
    assert any(name.endswith(second.block) for name in linecache.cache)
    second.cleanup()


def test_a_traceback_names_the_callers_file(model):
    actor = flight()
    tracer = actor.deserialize(payload(model, "undefined_name"), persistent(model))

    with pytest.raises(Exception) as raised:
        execute_traced_block(tracer, torch.float32)

    text = actor.format_error(raised.value)
    assert f'File "{FILE}", line 3' in text and actor.block not in text
    actor.cleanup()


def test_cancel_reaches_the_named_request_only():
    actor = flight()
    actor.flights = {"a": flight(), "b": flight()}

    asyncio.run(actor.cancel(request_id="b"))
    assert actor.flights["b"].kill_switch.is_set()
    assert not actor.flights["a"].kill_switch.is_set()

    asyncio.run(actor.cancel())
    assert actor.flights["a"].kill_switch.is_set()


def test_a_vllm_key_is_not_placed_on_the_default_actor():
    key = "nnsight.modeling.vllm.vllm.VLLM:openai-community/gpt2"

    response = Cluster().deploy({key: DeploymentConfig()})

    assert "operator" in response.results[key].error and not response.change
