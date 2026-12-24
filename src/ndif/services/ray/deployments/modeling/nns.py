"""Running a user's traced block, or a verified program, against a loaded model.

Kept apart from `base.py`: the tensor-parallel shards run it too, identically,
and importing `base.py` would pull Ray, boto3 and influxdb_client into a shard.
Building and running are separate calls so a tensor-parallel group can get
between them (see `ray/tp/host.py`).

A program (``format="program_ir"``) takes the same two steps with no pickle in
either direction: ``prepare_program_block`` decodes its msgpack frame and
verifies the IR, every uploaded module and every request's bindings against
this model; ``execute_program_block`` runs it and encodes the result frame.
"""

import hashlib
import time

import torch

from nnsight.intervention.source import STATE
from nnsight.program.bindings import validate_request_bindings
from nnsight.program.codec import (
    decode_payload,
    decompress,
    encode_result_frame,
)
from nnsight.program.dsl import VerificationError, build_schema
from nnsight.program.hf_executor import run_hf_program
from nnsight.program.interpret import site_of
from nnsight.program.ir import encode_ir, encode_module_ir
from nnsight.program.verify import verify_module_ir, verify_program
from nnsight.tracing.tracer import _saves, dec, inc

from .....common.errors import (
    ArchitectureMismatchError,
    PayloadError,
    ProgramVerificationError,
)
from .....common.telemetry import elapsed_ms

# Schemas a program cache keeps, one per state of the model's tree (a PEFT
# adapter adds modules in place); past it the oldest is dropped and rebuilt on
# return, first in first out. Per schema, the digests of IR already verified
# against it, capped because clients choose them.
_SCHEMAS_KEPT = 4
_VERIFIED_KEPT = 4096

# Failures of the device or the process group rather than of the request. Each class
# exists only in some torch releases, hence the lookups; the CUDA and distributed
# ones (OutOfMemoryError included) subclass RuntimeError directly, not AcceleratorError.
DEVICE_FAULTS = tuple(
    cls
    for cls in (getattr(torch, "AcceleratorError", None), getattr(torch.cuda, "CudaError", None))
    if cls is not None
)
_GROUP_FAULTS = DEVICE_FAULTS + tuple(
    cls for cls in (getattr(torch.distributed, "DistError", None),) if cls is not None
)
_INFRASTRUCTURE = _GROUP_FAULTS + tuple(
    cls
    for cls in (getattr(torch, "OutOfMemoryError", None), getattr(torch.cuda, "OutOfMemoryError", None))
    if cls is not None
)
# The same faults raised as a plain RuntimeError by a kernel or library wrapper.
_FAULT_MESSAGES = ("CUDA error:", "NCCL error", "CUBLAS_STATUS_", "cuDNN error:")


def is_infrastructure_error(error: BaseException, *, out_of_memory: bool = True) -> bool:
    """Whether ``error`` is a device, CUDA library or process-group failure, not the request's.

    ``out_of_memory=False`` leaves out a clean out-of-memory error, which every
    rank of a tensor-parallel group can raise without breaking the group.
    """
    if isinstance(error, _INFRASTRUCTURE if out_of_memory else _GROUP_FAULTS):
        return True
    return isinstance(error, RuntimeError) and any(text in str(error) for text in _FAULT_MESSAGES)


def request_dtype(dtype):
    """The autocast region a request's work runs inside.

    Autocasts tensors the user's code creates to the model's dtype, matching how
    the weights were loaded.

    ``cache_enabled=False`` (free: the weights are already in ``dtype``) because
    this region spans the whole request, not one forward pass. Autocast's cache
    keeps the half-precision copy it made of each fp32 leaf that requires grad and
    reuses it for the rest of the region. A block that creates parameters and steps
    an optimizer then runs every forward after the first against the snapshot taken
    before the first ``optimizer.step()``.

    Its own function because the in-process actor, the sandbox host (running the
    forward for a runner in another process) and each tensor-parallel shard need
    the identical region. Miss one and a script's numbers depend on where it runs,
    and tensor-parallel ranks would reduce tensors of different dtypes.
    """
    autocast_enabled = torch.cuda.is_available() and dtype in (
        torch.float16,
        torch.bfloat16,
    )
    return torch.autocast(
        device_type="cuda",
        dtype=dtype,
        enabled=autocast_enabled,
        cache_enabled=False,
    )


def prepare_traced_block(model, payload, compress, deserialize):
    """Rebuild a request's tracer against this process's live model."""
    deserialize_started = time.time()
    persistent_objects = model._remoteable_persistent_objects()
    tracer = deserialize(payload, persistent_objects, compress=compress)
    return tracer, elapsed_ms(deserialize_started)


def execute_traced_block(tracer, dtype):
    """Run an already-built block and return the values it saved."""
    with request_dtype(dtype):
        # Bracket execution in a trace scope (inc/dec), the way the client's
        # Tracer.__exit__ does, so nnsight's save() records into this thread's
        # save set and it's cleared afterward.
        inc()
        try:
            tracer.execute(tracer.info.code)
            saves = _saves()
            saved = {
                name: value
                for name, value in tracer.info.frame.f_locals.items()
                if id(value) in saves
            }
        finally:
            dec()

    return saved


def prepare_program_block(model, payload, compress, cache=None):
    """Decode a program request and verify it against this model; no pickle.

    ``cache`` (owned by the caller, e.g. the actor) keeps the model's schemas
    and the IR already verified against each, so a repeated program is
    checked once. Its key is a digest of the IR's raw msgpack encoding rather
    than the client's ``ir_hash`` field, so two payloads with distinct wire
    bytes never share a verification cache entry even if their sorted-key
    digests match.

    Raises:
        PayloadError: the bytes are not a readable program frame (including a
            tampered ``ir_hash``).
        ArchitectureMismatchError: the program names a module this model's
            tree does not have.
        ProgramVerificationError: the verifier or the binding check refused it.
    """
    started = time.time()
    try:
        decoded = decode_payload(decompress(payload) if compress else payload)
    except Exception as error:
        raise PayloadError(error) from error
    schema, verified = _schema_entry(model, {} if cache is None else cache)
    try:
        _verify(decoded, schema, verified)
    except ArchitectureMismatchError:
        raise
    except (VerificationError, ValueError, TypeError, RecursionError) as error:
        raise ProgramVerificationError(error) from error
    return decoded, elapsed_ms(started)


def execute_program_block(model, decoded, dtype):
    """Run a prepared program and return its result frame (``NNSRES\\x01...``).

    Raises:
        ProgramVerificationError: the executor refused the inputs, bindings or
            runtime shapes/budgets (a program has no caller Python frames, so
            every runtime refusal surfaces as a sentence rather than a server
            traceback).
    """
    with request_dtype(dtype):
        try:
            outputs = run_hf_program(
                model,
                decoded.ir,
                decoded.inputs,
                bindings=decoded.bindings,
                uploaded_modules=decoded.uploaded,
                max_new_tokens=decoded.max_new_tokens,
            )
        except (VerificationError, ValueError, RuntimeError, TypeError, IndexError) as error:
            # A device or process-group failure is the server's: it propagates so the
            # actor recovers (synchronizes, or restarts) instead of reporting a refusal.
            if is_infrastructure_error(error):
                raise
            # The program has no frames of the caller's; a traceback would show
            # only the server's.
            raise ProgramVerificationError(error) from error
    return encode_result_frame(outputs)


def _schema_entry(model, cache):
    # Keyed by every submodule's type and parameter shapes/dtypes/devices as
    # well as the root identity and active PEFT adapter: an in-place PEFT swap
    # (even between two LoRA adapters of different ranks sharing identical
    # submodule names) changes site shapes and must build a fresh schema.
    module = model._module
    tree = tuple(
        (
            name,
            type(sub),
            tuple((tuple(p.shape), p.dtype, p.device) for p in sub.parameters(recurse=False)),
        )
        for name, sub in module.named_modules()
    )
    key = (
        id(module),
        getattr(model, "peft", None),
        len(getattr(model, "_aliases", ())),
        tree,
    )
    if key not in cache:
        while len(cache) >= _SCHEMAS_KEPT:
            del cache[next(iter(cache))]
        cache[key] = (build_schema(model), {})
    return cache[key]


def _missing_module(ir, schema, *, max_nodes: int = 2048):
    # The first site or host-module path the model does not have. Capped at
    # `max_nodes` per phase with an O(1) set lookup so an oversized unverified
    # graph cannot force quadratic work before `verify_program` rejects it.
    known = set(schema.module_paths)
    for _, graph in ir.phases():
        if len(graph.nodes) > max_nodes:
            return None
        for node in graph.nodes:
            if node.op in ("read_site", "write_site", "skip_site"):
                try:
                    path = site_of(node).module_path
                except Exception:
                    continue
            elif node.op == "call_host_module":
                path = node.attrs.get("site_path") if isinstance(node.attrs, dict) else None
                if not isinstance(path, str):
                    continue
            else:
                continue
            if path and path not in known:
                return path
    return None


def _verify(decoded, schema, verified):
    # nnsight's own server entry point (`hf_executor._verify_payload`) does the
    # same checks; this one keys its cache by `_digest` and its schema by tree.
    ir = decoded.ir
    key = ("program", _digest(encode_ir(ir)))
    if key not in verified:
        missing = _missing_module(ir, schema)
        if missing is not None:
            raise ArchitectureMismatchError(missing)
        verify_program(ir, schema)
        _remember(verified, key)
    modes = {spec.name: spec.module_mode for spec in ir.bindings if spec.kind == "module"}
    for name, (mir, _) in decoded.uploaded.items():
        if name not in modes:
            raise ValueError(f"Uploaded module `{name}` is not a module binding of {ir.name}")
        key = ("module", _digest(encode_module_ir(mir)), modes[name])
        if key not in verified:
            verify_module_ir(mir, expected_mode=modes[name], width=schema.dims.get("d_model"))
            _remember(verified, key)
    bindings = decoded.bindings
    requests = bindings if isinstance(bindings, list) else [bindings]
    if not requests:
        raise ValueError("A program request must carry at least one binding dict")
    for request in requests:
        validate_request_bindings(
            ir, request, schema=schema, uploaded_modules=decoded.uploaded
        )


def _digest(encoded):
    return hashlib.sha256(encoded).hexdigest()


def _remember(verified, key):
    verified[key] = True
    while len(verified) > _VERIFIED_KEPT:
        del verified[next(iter(verified))]


def clear_sources(model):
    """Put back the forward of every module a block's ``.source`` instrumented."""
    for module in model._module.modules():
        state = module.__dict__.get(STATE)
        if state is not None and state.sourced:
            state.body, state.sourced = state.original, False
