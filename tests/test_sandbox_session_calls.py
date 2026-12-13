"""A module called in a session, between its traces, on the untrusted path.

A session holds ordinary Python between its traces, and calling a module there
(``model.lm_head(model.transformer.ln_f(hidden))``) is how a block applies the
logit lens to a value it read earlier, or trains a vector through the model's
own head. Inside a trace the runner parks the calling worker on a ``Call``
request. Between traces there is no worker, and ``IPCEnvoy.__call__`` switched
to a parent greenlet that was not there: the request failed with
``AttributeError: 'NoneType' object has no attribute 'switch'``.

There the call is now a message of its own, which ``SandboxDriver.pump``
answers, as it does a backward or a ``.device`` read between traces.

Same stack-free harness as ``test_sandbox_gradients``, whose helpers this
imports: each block runs in process (the trusted path) and in a runner (the
untrusted path), and what it saved is compared with ``torch.equal``.
"""

from __future__ import annotations

import gc
import io

import pytest

torch = pytest.importorskip("torch")
nnsight = pytest.importorskip("nnsight")

from test_sandbox_gradients import (  # noqa: F401  (the last two are fixtures)
    DEVICE,
    PROMPT,
    assert_matches_trusted,
    refusal,
    untrusted,
    float32_default,
    model,
)
from test_sandbox_iter_pins import REPO, Capture

from ndif.services.ray.deployments.modeling.nns import request_dtype
from ndif.services.ray.sandbox import host
from ndif.services.ray.sandbox.driver import SandboxDriver
from ndif.services.ray.sandbox.messages import Payload

# ------------------------------------------------------------------ blocks


def lens_after_the_trace(model, backend):
    # The logit lens, applied in the session to a value its trace read.
    out = None
    with model.session(backend=backend):
        out = nnsight.save({})
        with model.trace(PROMPT):
            hidden = model.transformer.h[5].output
        out["lens"] = model.lm_head(model.transformer.ln_f(hidden))
    return out


def call_with_no_trace(model, backend):
    # A tensor the block made, in a session that never traces: the request is
    # nothing but the call.
    out = None
    with model.session(backend=backend):
        out = nnsight.save({})
        made = torch.linspace(-1, 1, 3 * 768, device=DEVICE).reshape(1, 3, 768)
        out["normed"] = model.transformer.ln_f(made)
    return out


def call_then_the_modules_real_output(model, backend):
    # The call must not spend the module's occurrence in the trace after it
    # (#295, from the other side of a trace's end).
    out = None
    with model.session(backend=backend):
        out = nnsight.save({})
        with model.trace(PROMPT):
            hidden = model.transformer.h[5].output
        out["lens"] = model.transformer.ln_f(hidden)
        with model.trace(PROMPT):
            out["real"] = model.transformer.ln_f.output
    return out


def whole_block_with_a_keyword_argument(model, backend):
    out = None
    with model.session(backend=backend):
        out = nnsight.save({})
        with model.trace(PROMPT):
            hidden = model.transformer.h[2].output
        again = model.transformer.h[3](hidden, use_cache=False)
        out["again"] = again[0] if isinstance(again, tuple) else again
    return out


def watched_call(model, backend):
    # `hook=True` with no trace to watch it is an ordinary call in process.
    out = None
    with model.session(backend=backend):
        out = nnsight.save({})
        with model.trace(PROMPT):
            hidden = model.transformer.h[5].output
        out["normed"] = model.transformer.ln_f(hidden, hook=True)
    return out


def output_given_to_a_later_trace(model, backend):
    # The call's output is the host's tensor, and goes back to it in a swap.
    out = None
    with model.session(backend=backend):
        out = nnsight.save({})
        with model.trace(PROMPT):
            hidden = model.transformer.h[5].output
        normed = model.transformer.ln_f(hidden)
        with model.trace(PROMPT):
            model.transformer.h[5].output = normed
            out["logits"] = model.output.logits
    return out


def whole_model_then_a_trace(model, backend):
    # The root is a module like any other: the call runs every layer on the
    # host, and the trace after it still gets each layer's first occurrence.
    out = None
    with model.session(backend=backend):
        out = nnsight.save({})
        ids = model.tokenizer(PROMPT, return_tensors="pt").input_ids.to(DEVICE)
        out["called"] = model(ids).logits
        with model.trace(PROMPT):
            out["hidden"] = model.transformer.h[5].output
            out["traced"] = model.output.logits
    return out


def backward_through_the_whole_model(model, backend):
    out = None
    with model.session(backend=backend):
        out = nnsight.save({})
        with model.trace(PROMPT):
            embeds = model.transformer.wte.output
        delta = torch.zeros(768, device=DEVICE, requires_grad=True)
        logits = model(inputs_embeds=embeds + delta).logits
        logits[0, -1].logsumexp(-1).backward()
        out["grad"] = delta.grad
    return out


def backward_to_a_read(model, backend):
    # The loss is built from the calls' output, and its gradient goes back
    # through the host's modules to a value read in the trace.
    out = None
    with model.session(backend=backend):
        out = nnsight.save({})
        with model.trace(PROMPT):
            hidden = model.transformer.h[5].output
            hidden.requires_grad_(True)
        logits = model.lm_head(model.transformer.ln_f(hidden))
        logits[0, -1].logsumexp(-1).backward()
        out["grad"] = hidden.grad
    return out


def backward_to_a_leaf_the_block_made(model, backend):
    # The argument crosses with its graph, so the host's backward calls back
    # into the runner for the gradient of `delta`.
    out = None
    with model.session(backend=backend):
        out = nnsight.save({})
        with model.trace(PROMPT):
            hidden = model.transformer.h[5].output
        delta = torch.full((768,), 0.1, device=DEVICE, requires_grad=True)
        logits = model.lm_head(model.transformer.ln_f(hidden + delta))
        logits[0, -1].logsumexp(-1).backward()
        out["grad"] = delta.grad
    return out


def two_backwards_through_one_call(model, backend):
    out = None
    with model.session(backend=backend):
        out = nnsight.save({})
        with model.trace(PROMPT):
            hidden = model.transformer.h[5].output
        delta = torch.full((768,), 0.1, device=DEVICE, requires_grad=True)
        logits = model.lm_head(model.transformer.ln_f(hidden + delta))
        logits[0, -1].logsumexp(-1).backward(retain_graph=True)
        logits[0, -2].logsumexp(-1).backward()
        out["grad"] = delta.grad
    return out


def train_through_calls(model, backend):
    # One trace to read, then every step is two calls and a backward, with no
    # trace in the loop.
    out = None
    with model.session(backend=backend):
        out = nnsight.save({})
        with model.trace(PROMPT):
            hidden = model.transformer.h[5].output
        delta = torch.zeros(768, device=DEVICE, requires_grad=True)
        optimizer = torch.optim.SGD([delta], lr=0.01)
        for step in range(4):
            logits = model.lm_head(model.transformer.ln_f(hidden + delta))
            loss = -logits[0, -1].log_softmax(-1)[3]
            loss.backward()
            optimizer.step()
            optimizer.zero_grad()
        out["delta"] = delta.detach()
    return out


@pytest.mark.parametrize(
    "block",
    [
        lens_after_the_trace,
        call_with_no_trace,
        call_then_the_modules_real_output,
        whole_block_with_a_keyword_argument,
        watched_call,
        output_given_to_a_later_trace,
        whole_model_then_a_trace,
        backward_through_the_whole_model,
        backward_to_a_read,
        backward_to_a_leaf_the_block_made,
        two_backwards_through_one_call,
        train_through_calls,
    ],
    ids=lambda block: block.__name__,
)
def test_matches_the_trusted_path(model, block):
    assert_matches_trusted(model, block)


# ------------------------------------------------------------------ the limit


def test_a_backward_through_a_call_is_refused_once_a_later_trace_has_ended(model):
    # The call's argument crossed with its graph, and a trace's end releases the
    # graph behind everything the block has given the model so far. In process
    # this backward works.
    def block(model, backend):
        with model.session(backend=backend):
            with model.trace(PROMPT):
                hidden = model.transformer.h[5].output
            delta = torch.full((768,), 0.1, device=DEVICE, requires_grad=True)
            logits = model.lm_head(model.transformer.ln_f(hidden + delta))
            with model.trace(PROMPT):
                model.transformer.h[0].output
            logits[0, -1].logsumexp(-1).backward()
            nnsight.save(delta.grad)

    assert "when a trace ends" in str(refusal(model, block))


# ------------------------------------------------------------------ memory


def call_on_a_view_of_a_calls_output(model, backend):
    out = None
    with model.session(backend=backend):
        out = nnsight.save({})
        with model.trace(PROMPT):
            hidden = model.transformer.h[5].output
        delta = torch.zeros(768, device=DEVICE, requires_grad=True)
        normed = model.transformer.ln_f(hidden + delta)
        out["logits"] = model.lm_head(normed[:, -1]).detach()
    return out


def test_nothing_of_a_session_outlives_it(model):
    # The second call's argument reaches the first call's output, which joins
    # the two tensors the runner sent in one graph on the host.
    untrusted(model, call_on_a_view_of_a_calls_output)
    gc.collect()
    torch.cuda.synchronize()
    baseline = torch.cuda.memory_allocated()
    untrusted(model, call_on_a_view_of_a_calls_output)
    gc.collect()
    torch.cuda.synchronize()
    assert torch.cuda.memory_allocated() == baseline


# ------------------------------------------------------------------ autocast


def lens_on_a_float32_value(model, backend):
    out = None
    with model.session(backend=backend):
        out = nnsight.save({})
        with model.trace(PROMPT):
            hidden = model.transformer.h[5].output
        lifted = hidden.float() * 1.5
        out["lens"] = model.lm_head(model.transformer.ln_f(lifted))
    return out


def test_a_call_runs_in_the_models_autocast_region():
    # A half-precision model handed a float32 tensor. The trusted path runs the
    # whole request in `request_dtype`, where the module casts its input. The
    # host has to answer a call between traces in the same region: outside it
    # the module raises "expected scalar type Float but found BFloat16".
    from nnsight import TransformersModel

    half = torch.bfloat16
    try:
        model = TransformersModel(
            REPO, task="text-generation", device=DEVICE, dispatch=True, dtype=half
        )
    except Exception as error:  # no cached weights and no network, most likely
        pytest.skip(f"could not load {REPO}: {error}")
    model._module.requires_grad_(False)

    with request_dtype(half):
        expected = lens_on_a_float32_value(model, None)

    capture = Capture()
    lens_on_a_float32_value(model, capture)
    sandbox = host.spawn(model_key=model.to_model_key())
    link = sandbox.connection()
    try:
        link.send(Payload(capture.blob, False, str(half), {}))
        data, _ = SandboxDriver(model, half).pump(link)
    finally:
        link.close()
        sandbox.stop()
    saved = torch.load(io.BytesIO(data), weights_only=False)["out"]

    assert saved["lens"].dtype == expected["lens"].dtype
    assert torch.equal(saved["lens"], expected["lens"].cpu())
