"""Gradients on the untrusted path.

The model's graph is on the host and the block's is in the runner, joined where
tensors cross (``sandbox/autograd.py``): the runner takes the loss back to the
values it read, the host goes on from there, and a tensor the block gave the
model calls back into the runner for its gradients. Each equivalence test runs
the same block in process (the trusted path) and in a runner (the untrusted
path) and checks ``torch.equal``.

Uses the same stack-free harness as ``test_sandbox_iter_pins``: a model on a
GPU, a runner over a Unix socket, and a ``SandboxDriver`` driving it. Each block
sets ``out = None`` before the trace so the capture run returns ``None`` while
the trusted run returns the saved dict.
"""

from __future__ import annotations

import gc

import pytest

torch = pytest.importorskip("torch")
nnsight = pytest.importorskip("nnsight")

from test_sandbox_iter_pins import REPO, Capture, run_sandboxed

from ndif.services.ray.sandbox import driver
from ndif.services.ray.sandbox.driver import RunnerError

DEVICE = "cuda:0"

PROMPT = "The Eiffel Tower is in the city of"
OTHER = "Madison Square Garden is located in"
LLAMA = "hf-internal-testing/tiny-random-LlamaForCausalLM"


@pytest.fixture(autouse=True)
def float32_default():
    # The runner starts with float32 default dtype. `ModelEvaluator.__init__`
    # sets bfloat16 process-wide, which would otherwise make in-process blocks
    # create bfloat16 tensors after a controller test.
    before = torch.get_default_dtype()
    torch.set_default_dtype(torch.float32)
    yield
    torch.set_default_dtype(before)


def load(repo):
    from nnsight import TransformersModel

    try:
        model = TransformersModel(repo, task="text-generation", device=DEVICE, dispatch=True)
    except Exception as error:  # no cached weights and no network, most likely
        pytest.skip(f"could not load {repo}: {error}")
    # Frozen, as the server loads it (`BaseModelDeployment.load_from_disk`).
    model._module.requires_grad_(False)
    return model


@pytest.fixture(scope="module")
def model():
    return load(REPO)


@pytest.fixture(scope="module")
def llama():
    return load(LLAMA)


def untrusted(model, block):
    capture = Capture()
    block(model, capture)
    return run_sandboxed(model, capture.blob)["out"]


def assert_matches_trusted(model, block):
    expected = block(model, None)
    saved = untrusted(model, block)
    assert expected.keys() == saved.keys()
    for name, value in expected.items():
        assert torch.equal(saved[name], value.cpu()), name


# ------------------------------------------------------------------ blocks


def read_grad(model, backend):
    out = None
    with model.trace(PROMPT, backend=backend):
        out = nnsight.save({})
        act = model.transformer.h[1].output
        act.requires_grad_(True)
        loss = model.output.logits.sum()
        with loss.backward():
            out["grad"] = act.grad
    return out


def read_grad_after_bare_backward(model, backend):
    out = None
    with model.trace(PROMPT, backend=backend):
        out = nnsight.save({})
        act = model.transformer.h[1].output
        act.requires_grad_(True)
        model.output.logits.sum().backward()
        out["grad"] = act.grad
    return out


def backward_right_after_requires_grad(model, backend):
    # Start backward with no intervening park after `requires_grad_()`.
    out = None
    with model.trace(PROMPT, backend=backend):
        out = nnsight.save({})
        act = model.transformer.h[3].output
        act.requires_grad_(True)
        loss = act.pow(2).sum()
        with loss.backward():
            out["grad"] = act.grad
    return out


def edit_grad(model, backend):
    out = None
    with model.trace(PROMPT, backend=backend):
        out = nnsight.save({})
        early = model.transformer.h[0].output
        early.requires_grad_(True)
        late = model.transformer.h[2].output
        loss = model.output.logits.sum()
        with loss.backward():
            late.grad = late.grad * 2
            out["early_grad"] = early.grad
    return out


def steering_vector(model, backend):
    out = None
    with model.trace(PROMPT, backend=backend):
        out = nnsight.save({})
        hidden = model.transformer.h[1].output
        vector = torch.zeros(768, requires_grad=True, device=DEVICE)
        hidden[:] = hidden + vector
        model.output.logits[0, -1].logsumexp(-1).backward()
        out["vector_grad"] = vector.grad
    return out


def edit_grad_of_steered_read(model, backend):
    # Edit `.grad` inside a backward block for a read tensor edited in place.
    out = None
    with model.trace(PROMPT, backend=backend):
        out = nnsight.save({})
        hidden = model.transformer.h[1].output
        vector = torch.full((768,), 0.3, requires_grad=True, device=DEVICE)
        hidden[:] = hidden + vector
        loss = model.output.logits[0, -1].logsumexp(-1)
        with loss.backward():
            hidden.grad = hidden.grad * 4
        out["vector_grad"] = vector.grad
    return out


def training_loop(model, backend):
    out = None
    with model.session(backend=backend):
        out = nnsight.save({})
        delta = torch.zeros(768, requires_grad=True, device=DEVICE)
        optimizer = torch.optim.AdamW([delta], lr=0.05)
        for step in range(3):
            with model.trace(PROMPT):
                hidden = model.transformer.h[2].output
                model.transformer.h[2].output = hidden + delta
                loss = -model.output.logits[0, -1].log_softmax(-1)[3]
                loss.backward()
            optimizer.step()
            optimizer.zero_grad()
        out["delta"] = delta.detach()
    return out


def batched_invokes(model, backend):
    out = None
    with model.trace(backend=backend) as tracer:
        out = nnsight.save({})
        with tracer.invoke(PROMPT):
            hidden = model.transformer.h[1].output
            first = torch.zeros(768, requires_grad=True, device=DEVICE)
            hidden[:] = hidden + first
            late = model.transformer.h[3].output
            loss = model.output.logits[0, -1].logsumexp(-1)
            with loss.backward(retain_graph=True):
                out["first_late"] = late.grad
            out["first_grad"] = first.grad
        with tracer.invoke(OTHER):
            hidden = model.transformer.h[1].output
            second = torch.full((768,), 0.01, requires_grad=True, device=DEVICE)
            hidden[:] = hidden + second
            late = model.transformer.h[3].output
            loss = model.output.logits[0, -1].logsumexp(-1)
            with loss.backward(retain_graph=True):
                out["second_late"] = late.grad
            out["second_grad"] = second.grad
    return out


def second_backward_through_a_swapped_read(model, backend):
    # Both host backwards call back into the runner through the swap to reach
    # `act`, so its gradient accumulates across both passes.
    out = None
    with model.trace(PROMPT, backend=backend):
        out = nnsight.save({})
        act = model.transformer.h[1].output
        act.requires_grad_(True)
        model.transformer.h[1].output = act * 1.5
        loss = model.output.logits[0, -1].logsumexp(-1)
        loss.backward(retain_graph=True)
        loss.backward(retain_graph=True)
        out["grad"] = act.grad
    return out


def reset_grad_between_backwards(model, backend):
    out = None
    with model.trace(PROMPT, backend=backend):
        out = nnsight.save({})
        act = model.transformer.h[1].output
        act.requires_grad_(True)
        loss = model.output.logits[0, -1].logsumexp(-1)
        loss.backward(retain_graph=True)
        act.grad = None
        (loss * 3).backward()
        out["grad"] = act.grad
    return out


def steer_a_keyword_input(llama, backend):
    # Llama attention takes its hidden states as a keyword argument, so the
    # edited tensor sits in a dict; a zero vector leaves the values unchanged,
    # and the edit still has to join the two graphs.
    out = None
    with llama.trace(PROMPT, backend=backend):
        out = nnsight.save({})
        hidden = llama.model.layers[0].self_attn.input
        vector = torch.zeros(hidden.shape[-1], requires_grad=True, device=DEVICE)
        hidden[:] = hidden + vector
        llama.output.logits[0, -1].logsumexp(-1).backward()
        out["vector_grad"] = vector.grad
    return out


def call_a_module_first_in_a_backward_block(model, backend):
    # The backward block's first statement is a module call whose argument
    # requires grad, so the block's first park carries that tensor. A later
    # backward through the call's result must reach the argument.
    out = None
    with model.trace(PROMPT, backend=backend):
        out = nnsight.save({})
        late = model.transformer.h[2].output
        late.requires_grad_(True)
        scale = torch.full(late.shape, 2.0, requires_grad=True, device=DEVICE)
        loss = model.output.logits.sum()
        with loss.backward():
            normed = model.transformer.ln_f(scale * scale)
            out["late_grad"] = late.grad
        (normed * normed).sum().backward()
        out["scale_grad"] = scale.grad
    return out


def logit_lens_gradient(model, backend):
    # A gradient through a module the block calls itself, on the host.
    out = None
    with model.trace(PROMPT, backend=backend):
        out = nnsight.save({})
        hidden = model.transformer.h[3].output
        hidden.requires_grad_(True)
        lens = model.lm_head(model.transformer.ln_f(hidden))
        lens[0, -1].logsumexp(-1).backward()
        out["grad"] = hidden.grad
    return out


def logit_lens_steering(model, backend):
    # A vector the block made reaches the host only through such a call.
    out = None
    with model.trace(PROMPT, backend=backend):
        out = nnsight.save({})
        hidden = model.transformer.h[3].output
        vector = torch.full((768,), 0.1, requires_grad=True, device=DEVICE)
        lens = model.lm_head(model.transformer.ln_f(hidden + vector))
        lens[0, -1].logsumexp(-1).backward()
        out["vector_grad"] = vector.grad
    return out


def steer_around_the_residual(model, backend):
    # The block steers an attention output and the residual stream goes around
    # it, so the gradient of the earlier read arrives along two paths. Inside
    # the block it has to be whole.
    out = None
    with model.trace(PROMPT, backend=backend):
        out = nnsight.save({})
        early = model.transformer.h[0].output
        early.requires_grad_(True)
        attn = model.transformer.h[2].attn.output
        vector = torch.full((768,), 0.2, requires_grad=True, device=DEVICE)
        attn[0][:] = attn[0] + vector
        loss = model.output.logits[0, -1].logsumexp(-1)
        with loss.backward():
            out["early_grad"] = early.grad
        out["vector_grad"] = vector.grad
    return out


def replace_a_grad_with_a_tensor_that_requires_grad(model, backend):
    out = None
    with model.trace(PROMPT, backend=backend):
        out = nnsight.save({})
        early = model.transformer.h[0].output
        early.requires_grad_(True)
        late = model.transformer.h[2].output
        scale = torch.tensor(3.0, requires_grad=True, device=DEVICE)
        loss = model.output.logits.sum()
        with loss.backward():
            late.grad = late.grad * scale
            out["early_grad"] = early.grad
    return out


def grad_of_a_tensor_the_block_gave_the_model(model, backend):
    out = None
    with model.trace(PROMPT, backend=backend):
        out = nnsight.save({})
        vector = torch.full((768,), 0.1, requires_grad=True, device=DEVICE)
        given = model.transformer.h[1].output + vector
        model.transformer.h[1].output = given
        loss = model.output.logits[0, -1].logsumexp(-1)
        with loss.backward():
            out["given_grad"] = given.grad
        out["vector_grad"] = vector.grad
    return out


def use_an_edited_read_in_the_loss(model, backend):
    # The read is behind the loss twice: through the model, which goes on from
    # the edited value, and directly.
    out = None
    with model.trace(PROMPT, backend=backend):
        out = nnsight.save({})
        hidden = model.transformer.h[1].output
        vector = torch.full((768,), 0.1, requires_grad=True, device=DEVICE)
        hidden[:] = hidden + vector
        loss = model.output.logits[0, -1].logsumexp(-1) + hidden.pow(2).mean()
        loss.backward()
        out["vector_grad"] = vector.grad
    return out


def steer_twice(model, backend):
    # The second read requires grad on the host, because of the first edit, and
    # is edited in place too.
    out = None
    with model.trace(PROMPT, backend=backend):
        out = nnsight.save({})
        first = torch.full((768,), 0.1, requires_grad=True, device=DEVICE)
        second = torch.full((768,), 0.2, requires_grad=True, device=DEVICE)
        early = model.transformer.h[1].output
        early[:] = early + first
        late = model.transformer.h[4].output
        late[:] = late + second
        loss = model.output.logits[0, -1].logsumexp(-1) + late.mean()
        with loss.backward():
            out["late_grad"] = late.grad
        out["first_grad"] = first.grad
        out["second_grad"] = second.grad
    return out


def torch_autograd_backward(model, backend):
    out = None
    with model.trace(PROMPT, backend=backend):
        out = nnsight.save({})
        act = model.transformer.h[1].output
        act.requires_grad_(True)
        torch.autograd.backward(model.output.logits.sum())
        out["grad"] = act.grad
    return out


def backward_after_the_trace(model, backend):
    # The loss is built in the trace and taken back in the session, after it.
    out = None
    with model.session(backend=backend):
        out = nnsight.save({})
        vector = torch.full((768,), 0.3, requires_grad=True, device=DEVICE)
        with model.trace(PROMPT):
            hidden = model.transformer.h[1].output
            hidden.requires_grad_(True)
            loss = (model.output.logits[0, -1] * vector[0]).logsumexp(-1)
        loss.backward()
        out["vector_grad"] = vector.grad
        out["hidden_grad"] = hidden.grad
    return out


def a_later_trace_reaches_an_earlier_read(model, backend):
    # The second trace's loss reaches the first trace's read through a tensor
    # the block gave the model in the second.
    out = None
    with model.session(backend=backend):
        out = nnsight.save({})
        with model.trace(PROMPT):
            first = model.transformer.h[1].output
            first.requires_grad_(True)
            kept = first * 2.0
        with model.trace(PROMPT):
            hidden = model.transformer.h[1].output
            model.transformer.h[1].output = hidden + kept
            model.output.logits[0, -1].logsumexp(-1).backward()
        out["first_grad"] = first.grad
    return out


@pytest.mark.parametrize(
    "block",
    [
        read_grad,
        read_grad_after_bare_backward,
        backward_right_after_requires_grad,
        edit_grad,
        steering_vector,
        edit_grad_of_steered_read,
        training_loop,
        batched_invokes,
        second_backward_through_a_swapped_read,
        reset_grad_between_backwards,
        call_a_module_first_in_a_backward_block,
        logit_lens_gradient,
        logit_lens_steering,
        steer_around_the_residual,
        replace_a_grad_with_a_tensor_that_requires_grad,
        grad_of_a_tensor_the_block_gave_the_model,
        use_an_edited_read_in_the_loss,
        steer_twice,
        torch_autograd_backward,
        backward_after_the_trace,
        a_later_trace_reaches_an_earlier_read,
    ],
    ids=lambda block: block.__name__,
)
def test_matches_the_trusted_path(model, block):
    assert_matches_trusted(model, block)


def test_steering_a_keyword_input_matches_the_trusted_path(llama):
    assert_matches_trusted(llama, steer_a_keyword_input)


# ------------------------------------------------------------------ refusals


def refusal(model, block) -> RunnerError:
    with pytest.raises(RunnerError) as caught:
        untrusted(model, block)
    assert caught.value.cause_type == "NotImplementedError"
    return caught.value


def test_autograd_grad_is_refused(model):
    def block(model, backend):
        with model.trace(PROMPT, backend=backend):
            act = model.transformer.h[0].output
            act.requires_grad_(True)
            nnsight.save(torch.autograd.grad(model.output.logits.sum(), act))

    assert "torch.autograd.grad is not supported" in str(refusal(model, block))


def test_a_backward_in_a_later_trace_through_an_earlier_edit_is_refused(model):
    # The first trace's loss is behind its edit, and the graph behind an edit
    # goes when its trace ends.
    def block(model, backend):
        with model.session(backend=backend):
            vector = torch.full((768,), 0.2, requires_grad=True, device=DEVICE)
            with model.trace(PROMPT):
                hidden = model.transformer.h[1].output
                hidden[:] = hidden + vector
                loss = model.output.logits[0, -1].logsumexp(-1)
            with model.trace(OTHER):
                loss.backward()
            nnsight.save(vector.grad)

    assert "earlier trace" in str(refusal(model, block))


def test_a_backward_that_reaches_an_earlier_traces_edit_is_refused(model):
    # The second trace's loss reaches a value of the first trace, which the
    # model computed from the first trace's edit. An earlier version returned
    # `vector.grad` as None here, with no error.
    def block(model, backend):
        with model.session(backend=backend):
            vector = torch.full((768,), 0.2, requires_grad=True, device=DEVICE)
            with model.trace(PROMPT):
                hidden = model.transformer.h[0].output
                hidden[:] = hidden + vector
                kept = (model.transformer.h[1].output * 2.0).save()
            with model.trace(PROMPT):
                hidden = model.transformer.h[1].output
                model.transformer.h[1].output = hidden + kept
                model.output.logits[0, -1].logsumexp(-1).backward()
            nnsight.save(vector.grad)

    assert "earlier trace" in str(refusal(model, block))


def test_a_value_from_before_an_in_place_edit_is_refused(model):
    # `before` is computed from the read as it was, and the read is then edited
    # in place. The host's tensor has moved on, so there is nowhere to send a
    # gradient for its earlier value.
    def block(model, backend):
        with model.trace(PROMPT, backend=backend):
            vector = torch.full((768,), 0.2, requires_grad=True, device=DEVICE)
            early = model.transformer.h[0].output
            early[:] = early + vector
            late = model.transformer.h[2].output
            before = late + 1.0
            late[:] = late * 2.0
            (model.output.logits[0, -1].logsumexp(-1) + before.mean()).backward()
            nnsight.save(vector.grad)

    assert "before a later in-place edit" in str(refusal(model, block))


@pytest.mark.parametrize("method", ["register_hook", "retain_grad"])
def test_a_hook_on_a_read_is_refused(model, method):
    # Both ran without error before, and did nothing: the hook never fired, and
    # `.grad` stayed None.
    def block(model, backend):
        with model.trace(PROMPT, backend=backend):
            early = model.transformer.h[0].output
            early.requires_grad_(True)
            late = model.transformer.h[2].output
            if method == "register_hook":
                late.register_hook(lambda grad: None)
            else:
                late.retain_grad()
            model.output.logits.sum().backward()
            nnsight.save(early.grad)

    assert "with loss.backward():" in str(refusal(model, block))


def test_a_hook_on_a_tensor_of_the_blocks_own_still_works(model):
    def block(model, backend):
        out = None
        with model.trace(PROMPT, backend=backend):
            out = nnsight.save({})
            vector = torch.full((768,), 0.2, requires_grad=True, device=DEVICE)
            seen = []
            vector.register_hook(lambda grad: seen.append(grad))
            hidden = model.transformer.h[1].output
            scaled = vector * 2.0
            scaled.retain_grad()
            hidden[:] = hidden + scaled
            model.output.logits[0, -1].logsumexp(-1).backward()
            out["hooked"] = seen[0]
            out["retained"] = scaled.grad
        return out

    assert_matches_trusted(model, block)


def test_the_gradient_of_a_weight_is_refused(model):
    def block(model, backend):
        with model.trace(PROMPT, backend=backend):
            weight = model.transformer.h[0].ln_1.source.F_layer_norm_0.inputs[0][2]
            weight.requires_grad_(True)
            model.output.logits.sum().backward()
            nnsight.save(weight.grad)

    assert "model's own weights" in str(refusal(model, block))


def test_grad_of_a_tensor_the_model_never_had_is_refused_inside_a_block(model):
    def block(model, backend):
        with model.trace(PROMPT, backend=backend):
            vector = torch.full((768,), 0.2, requires_grad=True, device=DEVICE)
            hidden = model.transformer.h[1].output
            hidden[:] = hidden + vector
            loss = model.output.logits[0, -1].logsumexp(-1)
            with loss.backward():
                nnsight.save(vector.grad)

    assert "after the block" in str(refusal(model, block))


def test_a_backward_block_outside_a_trace_is_refused(model):
    def block(model, backend):
        with model.session(backend=backend):
            with model.trace(PROMPT):
                hidden = model.transformer.h[1].output
                hidden.requires_grad_(True)
                loss = model.output.logits.sum()
            with loss.backward():
                nnsight.save(hidden.grad)

    assert "outside a trace" in str(refusal(model, block))


@pytest.mark.parametrize(
    "call, said",
    [
        (lambda loss, act: loss.backward(create_graph=True), "create_graph"),
        (lambda loss, act: loss.backward(inputs=[act]), "inputs"),
        (lambda loss, act: torch.autograd.backward([loss, loss]), "one tensor at a time"),
    ],
    ids=["create_graph", "inputs", "several tensors"],
)
def test_what_a_backward_cannot_be_asked_for(model, call, said):
    def block(model, backend):
        with model.trace(PROMPT, backend=backend):
            act = model.transformer.h[1].output
            act.requires_grad_(True)
            call(model.output.logits.sum(), act)
            nnsight.save(act.grad)

    assert said in str(refusal(model, block))


def test_a_backward_inside_a_backward_block_is_refused(model):
    def block(model, backend):
        with model.trace(PROMPT, backend=backend):
            act = model.transformer.h[1].output
            act.requires_grad_(True)
            loss = model.output.logits.sum()
            with loss.backward(retain_graph=True):
                nnsight.save(act.grad)
                loss.backward()

    assert "inside a `with loss.backward():` block" in str(refusal(model, block))


# ------------------------------------------------------------------ memory


def test_nothing_of_a_request_outlives_it(model):
    # Steering joins the two graphs in a loop: the host's tensor holds the node
    # that calls the runner, and the runner's graph holds the host's tensor.
    untrusted(model, steering_vector)
    gc.collect()
    torch.cuda.synchronize()
    baseline = torch.cuda.memory_allocated()
    untrusted(model, steering_vector)
    gc.collect()
    torch.cuda.synchronize()
    assert torch.cuda.memory_allocated() == baseline


TRACES = 1000


def train_for_many_traces(model, backend):
    out = None
    with model.session(backend=backend):
        out = nnsight.save({})
        delta = torch.zeros(768, requires_grad=True, device=DEVICE)
        optimizer = torch.optim.SGD([delta], lr=0.01)
        used = []
        for step in range(TRACES):
            with model.trace(PROMPT):
                hidden = model.transformer.h[2].output
                hidden[:] = hidden + delta
                loss = -model.output.logits[0, -1].log_softmax(-1)[3]
                loss.backward()
            optimizer.step()
            optimizer.zero_grad()
            used.append(torch.cuda.memory_allocated())
        out["used"] = torch.tensor(used)
        out["delta"] = delta.detach()
    return out


def test_memory_is_flat_over_a_long_training_session(model):
    # Each trace's graph spans both processes, and neither can free its half
    # alone. What the runner sent goes at the end of each trace, and the host
    # lets go of a tensor when the runner does.
    host_used, host_held = [], []
    real = driver.SandboxDriver.interleave

    def interleave(self, link, message):
        host_used.append(torch.cuda.memory_allocated())
        host_held.append(len(link.mine))
        return real(self, link, message)

    driver.SandboxDriver.interleave = interleave
    try:
        saved = untrusted(model, train_for_many_traces)
    finally:
        driver.SandboxDriver.interleave = real

    runner_used = saved["used"].tolist()
    assert len(host_used) == len(runner_used) == TRACES
    assert saved["delta"].abs().sum() > 0
    warm, half = TRACES // 10, TRACES // 2
    for name, used in (("host", host_used), ("runner", runner_used), ("held", host_held)):
        assert max(used[half:]) <= max(used[warm:half]), (
            f"{name} memory grew: {used[warm]}, {used[half]}, {used[-1]}"
        )
