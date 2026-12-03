"""`.device` and `.devices` in an untrusted block name the host's card."""

from __future__ import annotations

import pytest

torch = pytest.importorskip("torch")
nnsight = pytest.importorskip("nnsight")

from test_sandbox_iter_pins import (  # noqa: F401  (model is a fixture)
    PROMPT,
    Capture,
    model,
    run_sandboxed,
)

VECTOR = torch.linspace(-50, 50, 768)


def test_a_vector_moved_to_model_device_steers(model):
    with model.trace(PROMPT):
        hidden = model.transformer.h[5].output
        hidden[:] += VECTOR.to(model.device)
        logits = model.lm_head.output.save()
    local = logits.cpu()

    capture = Capture()
    with model.trace(PROMPT, backend=capture):
        hidden = model.transformer.h[5].output
        hidden[:] += VECTOR.to(model.device)
        logits = model.lm_head.output.save()

    assert torch.allclose(run_sandboxed(model, capture.blob)["logits"].cpu(), local)


def test_each_module_reports_its_own_device_between_traces(model):
    # The CPU stands in for a second card. The host has no copy of `extra`.
    cpu = torch.device("cpu")
    model.transformer.h[11].to(cpu)
    try:
        capture = Capture()
        with model.session(backend=capture):
            layer = model.transformer.h[11]
            model.transformer.extra = torch.nn.Linear(4, 4)
            vals = nnsight.save([layer.device, layer.devices, model.transformer.extra.device])

        assert run_sandboxed(model, capture.blob)["vals"] == [cpu, {cpu}, cpu]
    finally:
        model.transformer.h[11].to("cuda:0")
