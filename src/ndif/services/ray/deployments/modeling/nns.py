"""Running a user's traced block against a loaded model.

The nnsight-facing half of a request: rebuild the tracer the client serialized,
run the block interleaved with the model's forward, and collect the values it
marked with ``nnsight.save()``. Everything around it — statuses, timeouts,
metrics, uploads — belongs to the actor in `base.py`.

Separate from that actor for two reasons. It is the one part of a request the
**tensor-parallel shards** also run, and they must run it *identically*. And a
shard has no use for the actor's world: importing
`base.py` would pull Ray, boto3 and influxdb_client into a process that only ever
runs a block, and connect to the object store on the way past.

Building the block and running it are separate calls because a tensor-parallel
group needs to get between them: every rank proves it can *build* the block
before any rank starts a forward pass, since deserializing is where a request
usually fails and the last point where one can fail safely (see
`ray/tp/host.py`). Every caller makes both calls, single-process ones included:
the base actor's `commit()` sits between them.
"""

import time
from typing import Optional

from nnsight.tracing.tracer import _saves, dec, inc

from .....common.telemetry import elapsed_ms


def seed_block(seed: Optional[int]) -> None:
    """Put this process's RNG in a known state before a block runs.

    ``None`` leaves it alone, which is the ordinary single-process case: two
    identical requests are *meant* to draw differently, and seeding every request
    would silently turn repeated sampling into repeated identical samples.

    A seed is passed when several processes have to draw the *same* numbers as
    each other within one request. Under tensor parallelism that is a correctness
    requirement rather than hygiene: ranks that sample differently generate
    different tokens, and the model's own all-reduces then sum activations
    computed from different sequences, so the answer is wrong on every rank
    rather than merely inconsistent. Many checkpoints ship ``do_sample: true``,
    so it applies to requests that never asked to sample.

    Here rather than in the tensor-parallel package because the processes that
    need it no longer all live there — a sandbox runner runs the block too, and
    it must seed exactly as a rank does.
    """
    if seed is None:
        return

    import torch

    torch.manual_seed(seed)


def prepare_traced_block(model, payload, compress, deserialize):
    """Rebuild a request's tracer against this process's live model.

    Split from :func:`execute_traced_block` because a tensor-parallel deployment
    needs the two apart: its shards prove they can *build* a block before rank 0
    commits to a forward pass, since a payload that fails to deserialize is the
    common failure and the last one that can still be reported without leaving
    the other ranks blocked in a collective.

    ``deserialize`` is the intended difference between callers: the actor passes
    ``BackendRequestModel.deserialize`` (which classifies failures into
    caller-facing errors), a bare shard passes nnsight's, whose errors go home as
    text over its own channel.

    Returns ``(tracer, deserialize_ms)``.
    """
    deserialize_started = time.time()
    persistent_objects = model._remoteable_persistent_objects()
    tracer = deserialize(payload, persistent_objects, compress=compress)
    return tracer, elapsed_ms(deserialize_started)


def execute_traced_block(tracer, seed: Optional[int] = None):
    """Run an already-built block and return the values it saved.

    Runs the block bracketed
    in a trace scope, and collects the values it marked with ``nnsight.save()``.

    Shared with the tensor-parallel shards rather than reimplemented there,
    because every rank has to execute a block *identically* — the seed in
    particular, since ranks that disagree on it reduce
    tensors computed from different things. Two copies of this would be two
    chances to drift.
    """
    # Immediately before the block, not before deserializing it: what has to
    # match across processes is the state the *user's* code draws from.
    seed_block(seed)
    # Bracket execution in a trace scope (inc/dec), the way the client's
    # Tracer.__exit__ does, so nnsight's save() records into this thread's
    # save set and it's cleared afterward, then collect the values the block
    # marked with nnsight.save() (by identity).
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

