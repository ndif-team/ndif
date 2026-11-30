"""A sandboxed block works on the host's own tensors, not on copies of them.

A value a block reads does not cross the socket as bytes: the runner builds a
tensor over the host's memory (``sandbox/share.py``, ``sandbox/wire.py``). So an
in-place edit in the block is an edit of the forward's tensor at that moment,
whenever the block makes it, and nothing has to be detected or sent back:

* An in-place edit of a module's input reaches everything else that holds the
  tensor. The input of a block's first norm is the residual stream, the same
  tensor the block adds back after attention.
* A read of a layer's ``.input`` carries the whole ``(args, kwargs)``, the KV
  cache included, and replaces nothing on the host: the cache the layer updates
  is still the one the forward holds.
* A tensor the block gives the model and then reads back is the same object.

One kind of tensor is never shared: the model's own. A value a block reads can
hold a module's ``weight`` itself, and an edit of that would stay in the model
after the request. The link sends a clone of any tensor stored where a
parameter or a buffer is, so the edit lands on the clone and is lost.

A tensor that is not on a GPU crosses by value.

Same harness as ``test_sandbox_iter_pins``, whose helpers this imports: no server
and no Ray, a real gpt2 on a GPU, a runner spawned over a Unix socket and a
``SandboxDriver`` pumping it. The trusted run is the ground truth.
"""

from __future__ import annotations

import io
import os
import signal
import threading
import time

import pytest

torch = pytest.importorskip("torch")
nnsight = pytest.importorskip("nnsight")

from test_sandbox_iter_pins import (  # noqa: F401  (model is a fixture)
    PROMPT,
    Capture,
    model,
    run_sandboxed,
)

from ndif.services.ray.sandbox import driver, host, wire
from ndif.services.ray.sandbox.controls import kept_by
from ndif.services.ray.sandbox.messages import Payload

GENERATE = dict(max_new_tokens=3, min_new_tokens=3, do_sample=False, use_cache=True)


@pytest.fixture(scope="module")
def frozen(model):
    """gpt2 as the actor serves it (``load_from_disk``): no parameter requires grad."""
    model._module.requires_grad_(False)
    return model


# ------------------------------------------------------------------ edits in place


def test_an_in_place_edit_reaches_the_residual_stream(frozen):
    model = frozen
    norm = model.transformer.h[5].ln_1

    with model.trace(PROMPT):
        norm.input[:] = 0
        logits = model.lm_head.output[0, -1].save()
    local = logits.cpu()

    capture = Capture()
    with model.trace(PROMPT, backend=capture):
        norm.input[:] = 0
        logits = model.lm_head.output[0, -1].save()

    saved = run_sandboxed(model, capture.blob)
    assert torch.equal(saved["logits"], local)


def test_an_in_place_edit_in_one_of_two_invokes(frozen):
    # With two invokes the block reads its own rows of the batch, a view.
    model = frozen
    norm = model.transformer.h[5].ln_1

    with model.trace() as tracer:
        with tracer.invoke(PROMPT):
            clean = model.lm_head.output[0, -1].save()
        with tracer.invoke(PROMPT):
            norm.input[:] = 0
            logits = model.lm_head.output[0, -1].save()
    local_clean, local = clean.cpu(), logits.cpu()

    capture = Capture()
    with model.trace(backend=capture) as tracer:
        with tracer.invoke(PROMPT):
            clean = model.lm_head.output[0, -1].save()
        with tracer.invoke(PROMPT):
            norm.input[:] = 0
            logits = model.lm_head.output[0, -1].save()

    saved = run_sandboxed(model, capture.blob)
    assert torch.equal(saved["clean"], local_clean)
    assert torch.equal(saved["logits"], local)
    assert not torch.allclose(local, local_clean)


def test_an_edit_made_after_the_next_read_reaches_the_forward(frozen):
    # The block keeps the residual stream, reads the attention's output, which
    # is later in the forward, and only then edits the stream. The block adds
    # the stream back after attention, so the edit still changes the result.
    model = frozen
    block = model.transformer.h[5]

    def run(backend):
        with model.trace(PROMPT, backend=backend):
            stream = block.ln_1.input
            attention = block.attn.output
            stream[:] = 0
            logits = model.lm_head.output[0, -1].save()
            unedited = attention[0].norm().save()
        return None if backend else (logits.cpu(), unedited.cpu())

    with model.trace(PROMPT):
        clean = model.lm_head.output[0, -1].save()
    local, local_unedited = run(None)
    capture = Capture()
    run(capture)

    saved = run_sandboxed(model, capture.blob)
    assert torch.equal(saved["logits"], local)
    assert torch.equal(saved["unedited"], local_unedited)
    assert not torch.allclose(local, clean.cpu())


def test_an_edit_through_data_reaches_the_host(frozen):
    model = frozen
    norm = model.transformer.h[5].ln_1

    with model.trace(PROMPT):
        norm.input.data[:] = 0
        logits = model.lm_head.output[0, -1].save()
    local = logits.cpu()

    capture = Capture()
    with model.trace(PROMPT, backend=capture):
        norm.input.data[:] = 0
        logits = model.lm_head.output[0, -1].save()

    saved = run_sandboxed(model, capture.blob)
    assert torch.equal(saved["logits"], local)


def test_reading_a_layer_input_keeps_the_kv_cache(frozen):
    # No edit at all: one read of a block's input on the first step of a cached
    # generate, then the logits of every step.
    model = frozen
    block = model.transformer.h[5]

    with model.generate(PROMPT, **GENERATE) as tracer:
        hidden = block.input.save()
        steps = nnsight.save([])
        for step in tracer.iter[:3]:
            steps.append(model.lm_head.output[0, -1].clone())
    local = [logits.detach().cpu() for logits in steps]

    capture = Capture()
    with model.generate(PROMPT, backend=capture, **GENERATE) as tracer:
        hidden = block.input.save()
        steps = nnsight.save([])
        for step in tracer.iter[:3]:
            steps.append(model.lm_head.output[0, -1].clone())

    saved = run_sandboxed(model, capture.blob)
    assert len(saved["steps"]) == len(local) == 3
    for step, (expected, actual) in enumerate(zip(local, saved["steps"])):
        assert torch.equal(actual, expected), f"step {step} diverged from the trusted run"


# ------------------------------------------------------------------ what crosses, and how


def test_a_tensor_the_block_gave_the_model_comes_back_as_itself(frozen):
    model = frozen

    def run(backend):
        with model.trace(PROMPT, backend=backend):
            given = model.transformer.h[1].output * 2
            model.transformer.h[1].output = given
            same = torch.tensor(model.transformer.h[2].input is given).save()
            logits = model.lm_head.output[0, -1].save()
        return None if backend else (same.cpu(), logits.cpu())

    local_same, local = run(None)
    capture = Capture()
    run(capture)

    saved = run_sandboxed(model, capture.blob)
    assert local_same and saved["same"]
    assert torch.equal(saved["logits"], local)


def test_a_tensor_made_on_the_cpu_crosses_by_value(frozen):
    # The block's replacement is not on a GPU, so there is no memory to share:
    # the host gets a copy, on the model's device.
    model = frozen

    with model.trace(PROMPT):
        model.transformer.h[1].output = torch.ones(1, 10, 768, device="cuda:0")
        logits = model.lm_head.output[0, -1].save()
    local = logits.cpu()

    capture = Capture()
    with model.trace(PROMPT, backend=capture):
        model.transformer.h[1].output = torch.ones(1, 10, 768)
        logits = model.lm_head.output[0, -1].save()

    saved = run_sandboxed(model, capture.blob)
    assert torch.equal(saved["logits"], local)


def run_watched(model, blob):
    """Run ``blob`` in a runner. Returns its saved values, the size of every
    frame the host sent, and the host's link as the request left it."""
    sandbox = host.spawn(model_key=model.to_model_key())
    link = sandbox.connection()
    sizes = []
    send_frame = wire.send_frame
    wire.send_frame = lambda sock, data: (sizes.append(len(data)), send_frame(sock, data))
    try:
        link.send(Payload(blob, False, "torch.float32", {}))
        data, _ = driver.SandboxDriver(model, torch.float32).pump(link)
        return torch.load(io.BytesIO(data), weights_only=False), sizes, link
    finally:
        wire.send_frame = send_frame
        sandbox.stop()


def test_a_read_sends_no_values(frozen):
    model = frozen
    prompt = " ".join([PROMPT] * 8)
    mlp = model.transformer.h[0].mlp

    capture = Capture()
    with model.trace(backend=capture) as tracer:
        with tracer.invoke(prompt):
            first = mlp.output.save()
        with tracer.invoke(prompt):
            second = mlp.output.save()

    saved, sizes, link = run_watched(model, capture.blob)
    link.close()
    rows = saved["first"].numel() * saved["first"].element_size()
    assert rows > 200_000
    # The request, the two reads, and `Done` with the model's whole output:
    # none of them carries a tensor's values.
    assert len(sizes) == 4
    assert max(sizes[1:]) < 16_384


def test_the_host_keeps_only_what_the_block_still_holds(frozen):
    # Twenty traces, each reading a layer into the same name. The host has to
    # keep a tensor while the block can still use it, and no longer.
    model = frozen
    held = []
    real = driver.SandboxDriver.interleave

    def interleave(self, link, message):
        held.append(len(link.mine))
        return real(self, link, message)

    capture = Capture()
    with model.session(backend=capture):
        for step in range(20):
            with model.trace(PROMPT):
                hidden = model.transformer.h[5].output
                total = hidden.sum().save()

    driver.SandboxDriver.interleave = interleave
    try:
        run_sandboxed(model, capture.blob)
    finally:
        driver.SandboxDriver.interleave = real
    assert len(held) == 20
    assert max(held) <= 2, held


# ------------------------------------------------------------------ the model's own tensors


def test_an_in_place_edit_of_a_weight_is_lost(frozen):
    # The third argument of the norm's F.layer_norm call is its `weight`. The
    # block is handed a clone of it, so the edit changes nothing.
    model = frozen
    weight = model._module.transformer.h[0].ln_1.weight
    before = weight.detach().clone()

    with model.trace(PROMPT):
        logits = model.lm_head.output[0, -1].save()
    local = logits.cpu()

    capture = Capture()
    with model.trace(PROMPT, backend=capture):
        model.transformer.h[0].ln_1.source.F_layer_norm_0.inputs[0][2][:] = 0
        logits = model.lm_head.output[0, -1].save()

    saved, _, link = run_watched(model, capture.blob)
    clones = len(link.clones)
    link.close()
    assert torch.equal(weight, before)
    assert torch.equal(saved["logits"], local)
    # The norm's weight and its bias, which is the fourth argument.
    assert clones == 2


def test_kept_by_finds_a_weight_under_any_view_of_it():
    module = torch.nn.BatchNorm1d(4).requires_grad_(False)
    kept = kept_by(module)
    for tensor in (module.weight, module.weight[2:], module.weight.detach(), module.running_mean):
        assert tensor.untyped_storage().data_ptr() in kept
    assert torch.zeros(4).untyped_storage().data_ptr() not in kept


# ------------------------------------------------------------------ a runner that dies


def test_a_runner_killed_mid_request_leaves_the_host_as_it_was(frozen):
    # The block holds host tensors, has given the model one of its own, and is
    # parked in a sleep when it is killed, as a timeout or a cancel kills it.
    model = frozen
    torch.cuda.synchronize()
    baseline = torch.cuda.memory_allocated()

    capture = Capture()
    with model.trace(PROMPT, backend=capture):
        import time as clock

        kept = [model.transformer.h[layer].output for layer in range(4)]
        model.transformer.h[4].output = model.transformer.h[4].output * 2
        clock.sleep(600)

    sandbox = host.spawn(model_key=model.to_model_key())
    link = sandbox.connection()
    pid = sandbox.process.pid

    def kill():
        time.sleep(3.0)
        os.kill(pid, signal.SIGKILL)

    threading.Thread(target=kill, daemon=True).start()
    try:
        link.send(Payload(capture.blob, False, "torch.float32", {}))
        with pytest.raises(ConnectionError):
            driver.SandboxDriver(model, torch.float32).pump(link)
    finally:
        link.close()
        sandbox.stop()
    model.interleaver.cancel()

    import gc

    gc.collect()
    torch.cuda.synchronize()
    assert torch.cuda.memory_allocated() == baseline

    # And the next request is served.
    with model.trace(PROMPT):
        logits = model.lm_head.output[0, -1].save()
    local = logits.cpu()
    capture = Capture()
    with model.trace(PROMPT, backend=capture):
        logits = model.lm_head.output[0, -1].save()
    assert torch.equal(run_sandboxed(model, capture.blob)["logits"], local)
