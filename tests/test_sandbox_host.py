"""The actor's half of a sandboxed request, without the actor.

The other harness files spawn a runner and pump it with a ``SandboxDriver``
themselves. That leaves out what the model actor does around it:
``SandboxModelDeployment.run_in_runner`` takes a warm runner from the pool, sends the
request as a ``Payload``, and hands the block's prints to the client. Only the
live-server suites reached that code.

Here a ``SandboxModelDeployment`` is built without its ``__init__`` (which loads a
model and needs Ray's cluster), given a real gpt2 on a GPU and a real pool of one
runner, and asked to run a request. No server. The deployment class lives behind
``import ray``, so this skips where ray is not installed.
"""

from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace

import pytest

torch = pytest.importorskip("torch")
nnsight = pytest.importorskip("nnsight")
pytest.importorskip("ray")

from test_sandbox_iter_pins import (  # noqa: F401  (model is a fixture)
    PROMPT,
    REPO,
    Capture,
    model,
)
from test_sandbox_template import gone_within


def deployment_for(model):
    """A ``SandboxModelDeployment`` around ``model``, with a pool of one runner."""
    from ndif.services.ray.sandbox.model import SandboxModelDeployment

    deployment = object.__new__(SandboxModelDeployment)
    deployment.model = model
    deployment.dtype = torch.float32
    deployment.model_key = model.to_model_key()
    deployment.gpu_mem_bytes_by_id = {}
    deployment.open_pool(pool_size=1)
    return deployment


def request_for(blob, responses):
    return SimpleNamespace(
        payload=blob,
        compress=False,
        env={},
        respond=lambda status, text: responses.append((status, text)),
    )


def test_a_request_runs_through_the_pool_and_its_prints_reach_the_client(model):
    from nnsight.schema.response import Status

    with model.trace(PROMPT):
        hidden = model.transformer.h[5].output.save()
    local = hidden.cpu()

    capture = Capture()
    with model.trace(PROMPT, backend=capture):
        print("from the block")
        hidden = model.transformer.h[5].output.save()

    deployment = deployment_for(model)
    responses = []
    try:
        data, deserialize_ms = deployment.run_in_runner(
            request_for(capture.blob, responses)
        )
    finally:
        deployment.discard_sandbox()
        deployment.close()

    saved = torch.load(io.BytesIO(data), weights_only=False)
    assert torch.allclose(saved["hidden"], local)
    assert deserialize_ms is not None
    assert (Status.LOG, "from the block") in responses


def test_a_runner_may_allocate_what_the_weights_leave_of_the_budget(model):
    from ndif.services.ray.sandbox.driver import RunnerError

    capture = Capture()
    with model.trace(PROMPT, backend=capture):
        fits = torch.empty(3 * 2**28, dtype=torch.uint8, device="cuda")
        torch.empty(2**31, dtype=torch.uint8, device="cuda")

    deployment = deployment_for(model)
    deployment.gpu_mem_bytes_by_id = {0: torch.cuda.memory_allocated(0) + 2**30}
    try:
        with pytest.raises(
            RunnerError, match=r"Tried to allocate 2\.00 GiB.* 1024\.00 MiB allowed"
        ):
            deployment.run_in_runner(request_for(capture.blob, []))
    finally:
        deployment.discard_sandbox()
        deployment.close()


def cut_short(model, monkeypatch):
    """Run a request whose runner is stopped mid-block, as a timeout or a cancel
    stops it. Returns whether the runner was still running each time the actor
    closed its link, which is when it frees the memory the two shared."""
    import threading
    import time

    from ndif.services.ray.sandbox import host
    from ndif.services.ray.sandbox.wire import Link

    capture = Capture()
    with model.trace(PROMPT, backend=capture):
        import time as clock

        kept = [model.transformer.h[layer].output for layer in range(4)]
        clock.sleep(60)

    deployment = deployment_for(model)
    stopped = {}
    running_at_close = []
    close = Link.close

    def watched(link):
        if "pid" in stopped:
            running_at_close.append(host.running(stopped["pid"]))
        close(link)

    def stop():
        # Once the request has its runner, and the block has had time to read
        # its four values and reach the sleep.
        while deployment.execution_sandbox is None:
            time.sleep(0.05)
        time.sleep(3.0)
        sandbox = deployment.execution_sandbox
        stopped["pid"] = sandbox.process if sandbox.template is not None else sandbox.process.pid
        sandbox.stop()  # what `interrupt` does

    monkeypatch.setattr(Link, "close", watched)
    threading.Thread(target=stop, daemon=True).start()
    try:
        with pytest.raises(ConnectionError):
            deployment.run_in_runner(request_for(capture.blob, []))
    finally:
        model.interleaver.cancel()
        deployment.discard_sandbox()
        deployment.close()
    return running_at_close


def test_a_request_cut_short_frees_shared_memory_only_once_its_runner_has_exited(
    model, monkeypatch
):
    # A killed runner can still have kernels queued that write to this process's
    # tensors until its CUDA context is gone, which is part of its exit. Closing
    # the link frees those tensors for the next request to reuse.
    assert cut_short(model, monkeypatch) == [False]


def test_a_request_the_runner_ended_itself_does_not_wait_for_its_exit(model, monkeypatch):
    # `End` and `Failed` are each sent after the runner has synchronized its
    # GPUs, so neither a finished block nor one that raised costs the wait.
    from ndif.services.ray.sandbox import host
    from ndif.services.ray.sandbox.driver import RunnerError

    waits = []
    monkeypatch.setattr(
        host.Sandbox, "wait", lambda self, timeout=5.0: waits.append(timeout) or True
    )

    finished = Capture()
    with model.trace(PROMPT, backend=finished):
        hidden = model.transformer.h[5].output.save()
    raised = Capture()
    with model.trace(PROMPT, backend=raised):
        hidden = model.transformer.h[5].output.save()
        raise ValueError("from the block")

    deployment = deployment_for(model)
    try:
        deployment.run_in_runner(request_for(finished.blob, []))
        deployment.discard_sandbox()
        with pytest.raises(RunnerError, match="from the block"):
            deployment.run_in_runner(request_for(raised.blob, []))
    finally:
        model.interleaver.cancel()
        deployment.discard_sandbox()
        deployment.close()
    assert waits == []


def test_a_parked_replica_keeps_no_runners_and_serves_again_once_restored(
    model, monkeypatch
):
    from ndif.services.ray.deployments.modeling.base import BaseModelDeployment

    # The base's half moves the weights between the card and the CPU, which is
    # not what this is about.
    async def park(self):
        self.cached = True

    monkeypatch.setattr(BaseModelDeployment, "to_cache", park)
    monkeypatch.setattr(BaseModelDeployment, "from_cache", lambda self, gpus: None)

    with model.trace(PROMPT):
        hidden = model.transformer.h[5].output.save()
    local = hidden.cpu()

    capture = Capture()
    with model.trace(PROMPT, backend=capture):
        hidden = model.transformer.h[5].output.save()

    deployment = deployment_for(model)
    try:
        parked = deployment.pool
        waiting = parked.ready.get(timeout=60)
        parked.ready.put(waiting)
        template = parked.template.server.process.pid

        asyncio.run(deployment.to_cache())
        assert gone_within(waiting.process, 5)
        assert gone_within(template, 5)
        with pytest.raises(RuntimeError, match="closed"):
            parked.acquire()

        deployment.from_cache({})
        assert deployment.pool is not parked
        data, _ = deployment.run_in_runner(request_for(capture.blob, []))
    finally:
        deployment.discard_sandbox()
        deployment.close()

    saved = torch.load(io.BytesIO(data), weights_only=False)
    assert torch.allclose(saved["hidden"], local)


def test_a_model_on_the_cpu_refuses_an_untrusted_request():
    # The block and the model share GPU memory, and this model has none.
    from nnsight import TransformersModel

    from ndif.common.errors import UntrustedOnCPUError
    from ndif.services.ray.sandbox.model import SandboxModelDeployment

    deployment = object.__new__(SandboxModelDeployment)
    deployment.model = TransformersModel(REPO, task="text-generation", device="cpu", dispatch=True)

    with pytest.raises(UntrustedOnCPUError, match="need a model on a GPU"):
        deployment.run_in_runner(request_for(b"", []))
