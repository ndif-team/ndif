"""`.device` and `.devices` in an untrusted block name where the host's module is.

The runner's model is a meta copy, so its own parameters are on meta. The
runner asks the host instead (``controls.devices``).

Same harness as ``test_sandbox_iter_pins``: a real gpt2 on a GPU, a runner
spawned over a Unix socket, a ``SandboxDriver`` pumping it, and the trusted run
as ground truth.
"""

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


def test_a_module_off_the_first_card_reports_its_own_device_between_traces(model):
    # The CPU stands in for a second card. A session body outside any trace has
    # no worker to park, which is where nnsight's remote-training guide reads
    # `module.device`.
    model.transformer.h[11].to("cpu")
    try:
        with model.session():
            layer = model.transformer.h[11]
            vals = nnsight.save([model.device, layer.device, layer.devices])
        local = vals

        capture = Capture()
        with model.session(backend=capture):
            layer = model.transformer.h[11]
            vals = nnsight.save([model.device, layer.device, layer.devices])

        assert run_sandboxed(model, capture.blob)["vals"] == local
    finally:
        model.transformer.h[11].to("cuda:0")
