"""Running a user's traced block against a loaded model.

Kept apart from `base.py`: the tensor-parallel shards run it too, identically,
and importing `base.py` would pull Ray, boto3 and influxdb_client into a shard.
Building and running are separate calls so a tensor-parallel group can get
between them (see `ray/tp/host.py`).
"""

import time

import torch

from nnsight.intervention.source import STATE
from nnsight.tracing.tracer import _saves, dec, inc

from .....common.telemetry import elapsed_ms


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


def clear_sources(model):
    """Put back the forward of every module a block's ``.source`` instrumented."""
    for module in model._module.modules():
        state = module.__dict__.get(STATE)
        if state is not None and state.sourced:
            state.body, state.sourced = state.original, False
