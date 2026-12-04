"""A request's ``.source`` does not stay on the model after the request."""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("ray", reason="the model actor is a Ray actor")
nnsight = pytest.importorskip("nnsight", reason="the model actor wraps an nnsight model")

import torch
from nnsight.intervention.source import STATE

from ndif.services.ray.deployments.modeling.base import BaseModelDeployment


class Net(torch.nn.Module):
    def __init__(self):
        super().__init__()
        self.linear = torch.nn.Linear(2, 2)

    def forward(self, x):
        return torch.relu(self.linear(x))


def test_cleanup_puts_back_a_sourced_forward():
    model = nnsight.NNsight(Net())
    actor = object.__new__(BaseModelDeployment)
    actor.model, actor.gpu_mem_bytes_by_id = model, {}
    actor.kill_switch = asyncio.Event()
    x = torch.ones(1, 2)

    with model.trace(x):
        first = model.source.torch_relu_0.output.save()
    state = model._module.__dict__[STATE]
    assert state.sourced

    actor.cleanup()

    assert state.body is state.original and not state.sourced
    with model.trace(x):
        second = model.source.torch_relu_0.output.save()
    assert torch.equal(first, second)
