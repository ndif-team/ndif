"""``format="program_ir"`` end to end, offline: the real nnsight client, the real
actor ``execute``, no Redis, Ray or GPU.

A program reaches the model in-process whoever sends it, because the server
decodes it without unpickling and verifies it before it runs; a pickled trace
reaches a runner unless it is trusted and ``NDIF_ALLOW_TRUSTED_PICKLE`` allows
it. The model is a toy on the CPU, with non-standard module names, where a
runner could not run at all (``UntrustedOnCPUError``). The tensor-parallel
actor runs as a real two-rank group over gloo on the CPU (``tp_cpu_group.py``),
on a tiny Llama with an uneven vocabulary.
"""

import asyncio
import contextlib
import json
import os
import pickle
import subprocess
import sys
import types

import msgspec
import pytest
import torch
from fastapi import HTTPException

from nnsight import NNsight
from nnsight.intervention.backends.remote import RemoteBackend
from nnsight.program.client import make_result_decoder, run_program
from nnsight.program.codec import PROGRAM_RESULT_MAGIC, encode_payload
from nnsight.program.dsl import (
    ModuleHandle,
    Scalar,
    Tensor,
    backward,
    backward_root,
    decode,
    keep_for_backward,
    prefill,
    program,
    save,
)
from nnsight.program.ir import compute_ir_hash
from nnsight.program.trace import trace_program, trace_uploaded_module
from nnsight.schema.response import Status

from ndif.common.errors import (
    ArchitectureMismatchError,
    PayloadError,
    ProgramVerificationError,
    RequestError,
)
from ndif.common.providers.objectstore import ObjectStoreProvider
from ndif.common.schema.request import BackendRequestModel
from ndif.services.api import auth
from ndif.services.api.auth import Identity
from ndif.services.ray.deployments.modeling import nns
from ndif.services.ray.deployments.modeling.base import BaseModelDeployment
from ndif.services.ray.sandbox import model as sandbox_model
from ndif.services.ray.sandbox.model import SandboxModelDeployment

D, V = 8, 11
INPUTS = {
    "input_ids": torch.tensor([[1, 2, 3, 4], [0, 0, 5, 6]]),
    "attention_mask": torch.tensor([[1, 1, 1, 1], [0, 0, 1, 1]]),
}


class _Block(torch.nn.Module):
    def __init__(self) -> None:
        super().__init__()
        self.pre_norm = torch.nn.LayerNorm(D)
        self.mix = torch.nn.Linear(D, D)

    def forward(self, x):
        return x + self.mix(self.pre_norm(x))


class _Toy(torch.nn.Module):
    def __init__(self) -> None:
        super().__init__()
        self.config = types.SimpleNamespace(hidden_size=D, vocab_size=V, num_hidden_layers=2)
        self.token_table = torch.nn.Embedding(V, D)
        self.decoder_blocks = torch.nn.ModuleList([_Block(), _Block()])
        self.final_norm = torch.nn.LayerNorm(D)
        self.output_projection = torch.nn.Linear(D, V)

    def forward(self, input_ids, attention_mask=None):
        x = self.token_table(input_ids)
        for block in self.decoder_blocks:
            x = block(x)
        return self.output_projection(self.final_norm(x))


class _ToyModel(NNsight):
    """The client's model: what ``Remotable`` gives a hub model, for a toy."""

    def to_model_key(self) -> str:
        return "toy"

    def _remoteable_get_env(self) -> dict:
        return {}


class LocalSAE(torch.nn.Module):
    """Defined only here: the server gets its traced IR and weights, never this class."""

    def __init__(self, width: int = D) -> None:
        super().__init__()
        self.W_enc = torch.nn.Parameter(torch.randn(width, 16))
        self.b_enc = torch.nn.Parameter(torch.randn(16))
        self.W_dec = torch.nn.Parameter(torch.randn(16, width))

    def forward(self, x):
        return torch.relu(x @ self.W_enc + self.b_enc) @ self.W_dec


@program
class SteerAndRead:
    vec: Tensor[("d_model",), "float32"]
    target: Scalar["int64", 0, "vocab_size"]
    sae: ModuleHandle["tokenwise"]

    @prefill
    def forward(self, model):
        h = model.decoder_blocks[0].output
        keep_for_backward("h", h)
        save("recon", self.sae(h))
        model.decoder_blocks[0].output = h + self.vec
        late = model.decoder_blocks[1].output
        save("lens", model.output_projection(model.final_norm(late))[-1])
        backward_root("root", model.logits[self.target])

    @decode
    def step(self, model):
        late = model.decoder_blocks[1].output
        save("step_lens", model.output_projection(model.final_norm(late))[-1])

    @backward(mode="standard_dx")
    def grad(self, grads):
        save("grad", grads["h"])


def _toy(cls=NNsight):
    torch.manual_seed(0)
    return cls(_Toy())


def _bindings():
    torch.manual_seed(1)
    return {"vec": torch.linspace(-1.0, 1.0, D), "target": 3, "sae": LocalSAE()}


def _refuse(*args, **kwargs):
    raise AssertionError("unpickled during a program request")


@pytest.fixture
def no_pickle(monkeypatch):
    """Client and server share this process, so this covers both."""
    monkeypatch.setattr(pickle, "loads", _refuse)
    monkeypatch.setattr(pickle, "load", _refuse)
    monkeypatch.setattr(torch, "load", _refuse)


@pytest.fixture
def actor(monkeypatch):
    """A sandbox actor serving the toy on the CPU, with no runner to give out."""
    deployment = object.__new__(SandboxModelDeployment)
    deployment.model = _toy()
    deployment.dtype = torch.float32
    deployment._program_cache = {}
    deployment.execution_ident = None
    deployment.execution_sandbox = None
    deployment.pool = types.SimpleNamespace(acquire=lambda: pytest.fail("acquired a runner"))
    monkeypatch.setattr(sandbox_model, "ALLOW_TRUSTED_PICKLE", False)
    return deployment


def _serve(actor, request, blob, tags=frozenset()):
    """What the queue hands the actor: the client's envelope, its payload, and ingress's tags."""
    backend_request = BackendRequestModel(**request.model_dump(), payload=blob, tags=set(tags))
    assert backend_request.is_program and not backend_request.trusted
    assert not isinstance(actor.execution_scope(backend_request), contextlib.nullcontext)
    data, _ = actor.execute(backend_request)
    return actor.prepare_result(backend_request, data)


def _program_blob(model, *, ir=None, bindings=None, inputs=INPUTS):
    """The payload ``run_program(remote=True)`` builds, from a chosen IR."""
    ir = ir or trace_program(SteerAndRead, model.schema())
    bindings = bindings or _bindings()
    upload = trace_uploaded_module(bindings.pop("sae"), name="sae", mode="tokenwise")
    return encode_payload(ir=ir, inputs=inputs, bindings={**bindings, "sae": upload}, max_new_tokens=3)


def _reject(actor, blob):
    request = BackendRequestModel(model_key="toy", format="program_ir", payload=blob)
    with pytest.raises(RequestError) as caught:
        actor.execute(request)
    message = actor.format_error(caught.value)
    assert "Traceback" not in message and "File \"" not in message
    return caught.value


@pytest.mark.parametrize("compress", [False, True])
def test_an_untagged_program_runs_in_process_and_matches_a_local_run(actor, no_pickle, compress):
    client = _toy(_ToyModel)
    local = client.run_program(SteerAndRead, INPUTS, max_new_tokens=3, **_bindings())

    backend = RemoteBackend(host="http://ndif.test")
    backend.compress = compress
    backend.result_decoder = make_result_decoder(compress)
    frames = []

    def request_bytes(request, blob):
        frame = _serve(actor, request, blob)
        frames.append(frame)
        return backend.finalize(frame)

    backend.request_bytes = request_bytes
    remote = run_program(
        client, SteerAndRead, (INPUTS,), bindings=None, named=_bindings(), params=None,
        max_new_tokens=3, fallback="raise", remote=True, backend=backend,
    )

    assert frames[0].startswith(PROGRAM_RESULT_MAGIC) != compress
    # The prefill's sample, then one per decode step.
    assert [len(out.tokens) for out in remote] == [4, 4]
    for here, there in zip(local, remote):
        assert here.tokens == there.tokens and here.saves.keys() == there.saves.keys()
        assert {"recon", "lens", "step_lens", "grad"} <= set(there.saves)
        for name in here.saves:
            for a, b in zip(here.saves[name], there.saves[name], strict=True):
                assert torch.equal(a, b), name


class TestRouting:
    def test_a_trusted_pickle_goes_to_a_runner_when_trusted_pickle_is_off(self, actor, monkeypatch):
        ran = []
        monkeypatch.setattr(SandboxModelDeployment, "run_in_runner", lambda self, request: ran.append(request))
        request = BackendRequestModel(model_key="toy", tags={"trusted"}, payload=b"")
        assert request.trusted and not request.is_program
        actor.execute(request)
        assert ran == [request]
        assert isinstance(actor.execution_scope(request), contextlib.nullcontext)

    def test_a_trusted_pickle_runs_in_process_when_allowed(self, actor, monkeypatch):
        monkeypatch.setattr(sandbox_model, "ALLOW_TRUSTED_PICKLE", True)
        assert sandbox_model._runs_in_process(BackendRequestModel(model_key="toy", tags={"trusted"}))
        assert not sandbox_model._runs_in_process(BackendRequestModel(model_key="toy"))

    def test_an_untagged_program_skips_the_runner(self, actor):
        request = BackendRequestModel(model_key="toy", format="program_ir", tags=set())
        assert sandbox_model._runs_in_process(request)


class TestRejection:
    def test_a_tampered_ir_hash_is_a_payload_error(self, actor):
        ir = trace_program(SteerAndRead, actor.model.schema())
        error = _reject(actor, _program_blob(actor.model, ir=msgspec.structs.replace(ir, name="other")))
        assert isinstance(error, PayloadError) and "ir_hash" in str(error)

    def test_a_tampered_module_ir_hash_is_a_payload_error(self, actor):
        ir = trace_program(SteerAndRead, actor.model.schema())
        mir, weights = trace_uploaded_module(LocalSAE(), name="sae", mode="tokenwise")
        bindings = {**_bindings(), "sae": (msgspec.structs.replace(mir, name="other"), weights)}
        error = _reject(actor, encode_payload(ir=ir, inputs=INPUTS, bindings=bindings))
        assert isinstance(error, PayloadError) and "ir_hash" in str(error)

    def test_a_rehashed_ir_calling_an_unlisted_op_is_refused(self, actor):
        ir = trace_program(SteerAndRead, actor.model.schema())
        nodes = list(ir.prefill.nodes)
        at = next(i for i, node in enumerate(nodes) if node.op == "call_torch")
        nodes[at] = msgspec.structs.replace(nodes[at], attrs={**nodes[at].attrs, "fn": "os.system"})
        forged = msgspec.structs.replace(ir, prefill=msgspec.structs.replace(ir.prefill, nodes=tuple(nodes)))
        forged = msgspec.structs.replace(forged, ir_hash=compute_ir_hash(forged))
        error = _reject(actor, _program_blob(actor.model, ir=forged))
        assert isinstance(error, ProgramVerificationError) and "allowlist" in str(error)

    def test_a_rehashed_ir_mixing_requests_is_refused(self, actor):
        ir = trace_program(SteerAndRead, actor.model.schema())
        nodes = list(ir.prefill.nodes)
        at = next(i for i, node in enumerate(nodes) if node.op == "write_site")
        source = nodes[at].inputs[0]
        # The written value becomes every token row of the batch summed: one
        # request's activations would reach the other's.
        nodes[source] = msgspec.structs.replace(
            nodes[source], op="call_torch", inputs=nodes[source].inputs[:1],
            attrs={"fn": "torch.sum", "args": [{"$in": 0}, 0], "kwargs": {"keepdim": True}},
        )
        forged = msgspec.structs.replace(ir, prefill=msgspec.structs.replace(ir.prefill, nodes=tuple(nodes)))
        forged = msgspec.structs.replace(forged, ir_hash=compute_ir_hash(forged))
        error = _reject(actor, _program_blob(actor.model, ir=forged))
        assert isinstance(error, ProgramVerificationError)

    def test_an_out_of_bounds_scalar_binding_is_refused(self, actor):
        error = _reject(actor, _program_blob(actor.model, bindings={**_bindings(), "target": V}))
        assert isinstance(error, ProgramVerificationError) and "outside" in str(error)
        assert actor.format_error(error).startswith("The server refused your program")

    def test_a_token_id_outside_the_vocabulary_is_refused(self, actor):
        inputs = {"input_ids": torch.tensor([[1, 2, V]])}
        error = _reject(actor, _program_blob(actor.model, inputs=inputs))
        assert isinstance(error, ProgramVerificationError) and "token id" in str(error)

    def test_a_site_the_server_model_lacks_is_an_architecture_mismatch(self, actor):
        @program
        class Deeper:
            @prefill
            def forward(self, model):
                save("h", model.decoder_blocks[2].output)

        class _Deeper(_Toy):
            def __init__(self):
                super().__init__()
                self.decoder_blocks.append(_Block())

        ir = trace_program(Deeper, NNsight(_Deeper()).schema())
        error = _reject(actor, encode_payload(ir=ir, inputs=INPUTS))
        assert isinstance(error, ArchitectureMismatchError) and "decoder_blocks.2" in str(error)


class TestVerifiedCache:
    def test_a_colliding_ir_hash_is_verified_again(self, actor, monkeypatch):
        ir = trace_program(SteerAndRead, actor.model.schema())
        nodes = list(ir.prefill.nodes)
        at = next(i for i, node in enumerate(nodes) if node.op == "call_torch")

        def with_extra(extra_dict):
            changed = nodes[:at] + [msgspec.structs.replace(nodes[at], attrs={**nodes[at].attrs, **extra_dict})] + nodes[at + 1 :]
            variant = msgspec.structs.replace(ir, prefill=msgspec.structs.replace(ir.prefill, nodes=tuple(changed)))
            return msgspec.structs.replace(variant, ir_hash=compute_ir_hash(variant))

        # Canonical msgpack hashing distinguishes None from NaN upstream.
        assert with_extra({"extra": None}).ir_hash != with_extra({"extra": float("nan")}).ir_hash

        # Different dict insertion orders share canonical sorted-key ir_hash, yet
        # produce distinct raw msgpack wire bytes; NDIF keys its cache on raw wire
        # bytes so distinct payloads still verify independently.
        first, second = with_extra({"a": 1, "b": 2}), with_extra({"b": 2, "a": 1})
        assert first.ir_hash == second.ir_hash
        verified = []
        monkeypatch.setattr(nns, "verify_program", lambda ir, schema: verified.append(ir))
        for candidate in (first, second, first):
            nns.prepare_program_block(actor.model, _program_blob(actor.model, ir=candidate), False, actor._program_cache)
        assert len(verified) == 2

    def test_a_module_added_or_resized_in_place_reaches_the_schema(self, actor):
        @program
        class Probe:
            @prefill
            def forward(self, model):
                save("h", model.probe_head.output)

        nns.prepare_program_block(actor.model, _program_blob(actor.model), False, actor._program_cache)
        # What a PEFT adapter does: new modules under the same root module, or
        # swapping between two LoRA ranks under identical submodule names.
        actor.model._module.add_module("probe_head", torch.nn.Linear(D, 4))
        ir4 = trace_program(Probe, NNsight(actor.model._module).schema())
        nns.prepare_program_block(actor.model, encode_payload(ir=ir4, inputs=INPUTS), False, actor._program_cache)
        assert len(actor._program_cache) == 2

        actor.model._module.add_module("probe_head", torch.nn.Linear(D, 16))
        ir16 = trace_program(Probe, NNsight(actor.model._module).schema())
        nns.prepare_program_block(actor.model, encode_payload(ir=ir16, inputs=INPUTS), False, actor._program_cache)
        assert len(actor._program_cache) == 3

    def test_runtime_failure_and_binary_ws_frame_never_leak_or_unpickle(self, actor):
        from nnsight.intervention.backends.remote import RemoteError

        # An uploaded module returning the wrong output width for write_site raises
        # RuntimeError at execution time; NDIF wraps it in ProgramVerificationError
        # (a single sentence, zero server stack frames).
        class WrongWidth(torch.nn.Module):
            def forward(self, x):
                return torch.nn.functional.linear(x, torch.ones(D + 2, D))

        @program
        class BadWrite:
            m: ModuleHandle["tokenwise"]

            @prefill
            def forward(self, model):
                model.decoder_blocks[0].output = self.m(model.decoder_blocks[0].output)

        ir = trace_program(BadWrite, actor.model.schema())
        mir, weights = trace_uploaded_module(WrongWidth(), name="m", mode="tokenwise")
        blob = encode_payload(ir=ir, inputs=INPUTS, bindings={"m": (mir, weights)})
        prepared, _ = nns.prepare_program_block(actor.model, blob, False, actor._program_cache)
        with pytest.raises(ProgramVerificationError) as caught:
            nns.execute_program_block(actor.model, prepared, torch.float32)
        formatted = actor.format_error(caught.value)
        assert "Traceback" not in formatted and "ndif/services" not in formatted

        # Client refuses binary WebSocket frames when expecting a program result.
        backend = RemoteBackend(host="http://ndif.test")
        backend.result_decoder = make_result_decoder(False)
        with pytest.raises(RemoteError, match="Refusing binary pickled response"):
            backend.parse(b"\x80\x04malicious")


def _cuda_error():
    # CudaError's constructor looks its message up in the CUDA runtime, absent on a CPU host.
    error = torch.cuda.CudaError.__new__(torch.cuda.CudaError)
    error.args = ("an illegal memory access was encountered",)
    return error


class TestInfrastructureErrors:
    @pytest.mark.parametrize(
        "error",
        [
            torch.cuda.OutOfMemoryError("CUDA out of memory. Tried to allocate 2.00 GiB"),
            _cuda_error(),
            RuntimeError("CUDA error: an illegal memory access was encountered"),
            torch.distributed.DistBackendError("NCCL error in: ProcessGroupNCCL.cpp, unhandled system error"),
        ],
        ids=["out-of-memory", "cuda-error-class", "cuda-error-message", "dist-backend-error"],
    )
    def test_a_device_or_group_failure_is_not_a_refusal(self, actor, monkeypatch, error):
        raised = [error, RuntimeError("A write of shape (2, 3) to site decoder_blocks.0.output of shape (2, 4)")]

        def fail(*args, **kwargs):
            raise raised.pop(0)

        monkeypatch.setattr(nns, "run_hf_program", fail)
        decoded = types.SimpleNamespace(ir=None, inputs=None, bindings=None, uploaded=None, max_new_tokens=0)
        with pytest.raises(type(error)) as caught:
            nns.execute_program_block(actor.model, decoded, torch.float32)
        assert not isinstance(caught.value, ProgramVerificationError)
        with pytest.raises(ProgramVerificationError):  # the program's own runtime refusal still is one
            nns.execute_program_block(actor.model, decoded, torch.float32)

    def test_a_programs_out_of_memory_error_is_reported_without_server_frames(self, actor):
        try:
            raise torch.cuda.OutOfMemoryError("CUDA out of memory. Tried to allocate 2.00 GiB")
        except torch.cuda.OutOfMemoryError as error:
            caught = error
        request = BackendRequestModel(model_key="toy", format="program_ir", payload=b"")
        message = actor.format_error(caught, request)
        assert message == "OutOfMemoryError: CUDA out of memory. Tried to allocate 2.00 GiB"
        assert "Traceback" in actor.format_error(caught)  # a trace's failure keeps its traceback

    @pytest.mark.parametrize(
        "rank_zero_error, restarted",
        [
            (torch.distributed.DistBackendError("NCCL error: unhandled cuda error"), True),
            (torch.cuda.OutOfMemoryError("CUDA out of memory."), False),
        ],
        ids=["nccl-error", "out-of-memory-on-every-rank"],
    )
    def test_a_broken_tensor_parallel_group_restarts_without_synchronizing(self, monkeypatch, rank_zero_error, restarted):
        from ndif.services.ray.tp.model import TPModelDeployment

        calls = []
        group = types.SimpleNamespace(
            stop=lambda: calls.append("stop"), healthy=True, collect=lambda timeout: (["rank 1 raised it too"], [])
        )
        deployment = object.__new__(TPModelDeployment)
        deployment.model_key, deployment.group, deployment.committed = "toy", group, True
        deployment.abort = types.SimpleNamespace(disarm=lambda: calls.append("disarm"))
        deployment.rank_zero_raised, deployment.rank_zero_error = True, rank_zero_error
        monkeypatch.setattr(BaseModelDeployment, "cleanup", lambda self: calls.append("synchronize"))
        monkeypatch.setattr(BaseModelDeployment, "restart", lambda self: calls.append("restart"))
        deployment.cleanup()
        if restarted:
            assert calls == ["disarm", "stop", "restart"] and deployment.group is None
        else:
            assert calls == ["disarm", "synchronize"] and deployment.group is group


TP_PROMPTS = ["w2 w3", "w2 w3 w4 w5 w6"]
TP_HIDDEN = 32


@program
class ShardedSteer:
    vec: Tensor[("d_model",), "float32"]
    target: Scalar["int64", 0, "vocab_size"]
    sae: ModuleHandle["tokenwise"]

    @prefill
    def forward(self, model):
        gate = model.model.layers[0].mlp.gate_proj.output  # column-parallel: each rank holds half
        keep_for_backward("gate", gate)
        save("gate", gate)
        h = model.model.layers[0].output
        save("recon", self.sae(h))
        model.model.layers[0].output = h + self.vec
        backward_root("root", model.logits[self.target])

    @decode
    def step(self, model):
        save("step_gate", model.model.layers[0].mlp.gate_proj.output[-1])

    @backward(mode="standard_dx")
    def grad(self, grads):
        save("grad", grads["gate"])


def _llama(path):
    """A tiny Llama whose vocabulary (129) does not split evenly over two ranks, and its tokenizer."""
    from tokenizers import Tokenizer, models, pre_tokenizers
    from transformers import LlamaConfig, LlamaForCausalLM, PreTrainedTokenizerFast

    config = LlamaConfig(
        hidden_size=TP_HIDDEN, intermediate_size=64, num_hidden_layers=2, num_attention_heads=4,
        num_key_value_heads=2, vocab_size=129, tie_word_embeddings=True, pad_token_id=0,
    )
    torch.manual_seed(0)
    LlamaForCausalLM(config).save_pretrained(path)
    vocab = {"<pad>": 0, "<unk>": 1, **{f"w{index}": index for index in range(2, 129)}}
    tokenizer = Tokenizer(models.WordLevel(vocab, unk_token="<unk>"))
    tokenizer.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
    PreTrainedTokenizerFast(
        tokenizer_object=tokenizer, pad_token="<pad>", unk_token="<unk>", padding_side="left"
    ).save_pretrained(path)


def _supports_tensor_parallel() -> bool:
    import transformers
    from packaging.version import Version

    from nnsight.modeling.tp.fragments import MINIMUM_TRANSFORMERS

    return Version(transformers.__version__).release >= Version(MINIMUM_TRANSFORMERS).release


@pytest.fixture
def float32_default():
    # `ModelEvaluator.__init__` sets bfloat16 process-wide; the group in `tp_cpu_group.py`
    # loads float32, so the local model, SAE and checkpoint here must be float32 too.
    before = torch.get_default_dtype()
    torch.set_default_dtype(torch.float32)
    yield
    torch.set_default_dtype(before)


@pytest.mark.skipif(not _supports_tensor_parallel(), reason="tensor parallelism needs a newer transformers")
def test_a_tensor_parallel_group_runs_programs_and_stands_down_after_a_refused_one(tmp_path, monkeypatch, float32_default):
    from nnsight import TransformersModel
    from nnsight.modeling.huggingface import _ID_CACHE
    from nnsight.program.codec import decode_result_frame

    repo = tmp_path / "llama"
    _llama(repo)
    monkeypatch.setitem(_ID_CACHE, str(repo), str(repo))  # a local checkpoint has no Hub id to canonicalize
    client = TransformersModel(str(repo), task="text-generation", dispatch=True, device_map={"": "cpu"}, dtype=torch.float32)
    bindings = {"vec": torch.linspace(-1.0, 1.0, TP_HIDDEN), "target": 3, "sae": LocalSAE(TP_HIDDEN)}
    local = client.run_program(ShardedSteer, TP_PROMPTS, max_new_tokens=2, **bindings)

    ir = trace_program(ShardedSteer, client.schema())
    requests = {
        "first": (TP_PROMPTS, 3),
        "refused": (TP_PROMPTS, 500),  # out of the binding's bounds: refused in phase 1
        "failing": ({"input_ids": torch.tensor([[2, 3, 500]])}, 3),  # refused by the run itself, after GO
        "second": (TP_PROMPTS, 3),
    }
    for name, (inputs, target) in requests.items():
        values = {**bindings, "target": target}
        upload = trace_uploaded_module(values.pop("sae"), name="sae", mode="tokenwise")
        blob = encode_payload(ir=ir, inputs=inputs, bindings={**values, "sae": upload}, max_new_tokens=2)
        (tmp_path / f"{name}.bin").write_bytes(blob)

    helper = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tp_cpu_group.py")
    command = [sys.executable, helper, "rank0", client.to_model_key(), str(tmp_path), *requests]
    completed = subprocess.run(
        command, env={**os.environ, "OMP_NUM_THREADS": "1"}, capture_output=True, text=True, timeout=600
    )
    assert completed.returncode == 0, completed.stderr[-6000:]
    outcomes = json.loads((tmp_path / "outcomes.json").read_text())
    assert outcomes["sharded"]

    # Phase 1 refused the out-of-bounds binding on the shard, before any rank went ahead:
    # the shard was stood down (SKIP -> IDLE) and the group settled without a restart.
    refused = outcomes["refused"]
    assert refused["error"].startswith("ShardError") and "target" in refused["error"]
    assert not refused["committed"] and refused["stood_down"] and refused["settled"]

    # Past GO, every rank refused the same token id the same way, so the group settled too.
    failing = outcomes["failing"]
    assert failing["error"].startswith("ProgramVerificationError") and "token id" in failing["error"]
    assert failing["committed"] and failing["settled"]

    # Before and after it, the same group ran the program and matched one process.
    for name in ("first", "second"):
        assert outcomes[name] == {"error": None, "committed": True, "stood_down": True, "settled": True}
        remote = decode_result_frame((tmp_path / f"{name}.frame").read_bytes())
        for here, there in zip(local, remote, strict=True):
            assert here.tokens == there.tokens and len(here.tokens) == 3
            assert here.saves.keys() == there.saves.keys() == {"gate", "recon", "step_gate", "grad"}
            for key in here.saves:
                for a, b in zip(here.saves[key], there.saves[key], strict=True):
                    torch.testing.assert_close(b, a.detach(), atol=1e-4, rtol=1e-4, msg=f"{name} {key}")


@pytest.mark.parametrize("fmt", ["pickle", "program_ir"])
def test_only_a_pickled_trace_returns_its_result_inline(monkeypatch, fmt):
    # The inline route torch.saves the response and the client torch.loads it,
    # so a program's frame always goes through the object store as bytes.
    monkeypatch.setattr(ObjectStoreProvider, "max_socket_result_bytes", 1 << 20)
    actor = object.__new__(BaseModelDeployment)
    actor.model_key, actor.replica_id, actor.cached = "toy", "r", False
    actor.execution_timeout, actor.gpu_mem_bytes_by_id = None, {}
    actor.kill_switch, actor.kill_reason, actor.execution_ident = asyncio.Event(), None, None
    actor.model = types.SimpleNamespace(
        _remoteable_set_env=lambda env: None,
        interleaver=types.SimpleNamespace(cancel=lambda: None),
        _module=torch.nn.Module(),
    )
    actor.execute = lambda request: (b"frame", 0.0)
    actor.upload_bytes = lambda request, blob: "url"
    request = BackendRequestModel(model_key="toy", session_id="s", format=fmt)
    sent = []
    monkeypatch.setattr(
        BackendRequestModel, "respond",
        lambda self, status, *args, **kwargs: sent.append((status, kwargs)),
    )
    asyncio.run(actor.run(request))
    status, completed = sent[-1]
    assert status == Status.COMPLETED
    assert completed["pickled"] == (fmt == "pickle")
    assert completed["data"] == (b"frame" if fmt == "pickle" else "url")


def _validate(monkeypatch, identity, data):
    async def verify(api_key):
        return identity

    monkeypatch.setattr(auth, "verify_api_key", verify)
    http_request = types.SimpleNamespace(state=types.SimpleNamespace())
    return asyncio.run(auth.validate_request(http_request, data=data, api_key="key"))


class TestIngress:
    def test_an_untagged_key_keeps_its_program_format(self, monkeypatch):
        data = BackendRequestModel(model_key="toy", format="program_ir").model_dump_json(exclude_unset=True)
        request = _validate(monkeypatch, Identity(key_id="k", user_id="u", user_tags=[]), data)
        assert request.is_program and request.tags == set() and not request.trusted

    def test_an_unknown_format_is_a_422(self, monkeypatch):
        with pytest.raises(HTTPException) as caught:
            _validate(monkeypatch, None, '{"model_key": "toy", "format": "evil"}')
        assert caught.value.status_code == 422
