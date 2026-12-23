"""What a host and a runner say to each other: one class per message.

Both ends import this module, so the classes are the catalog. A message crosses
the socket whole, as one object, and the receiver tells messages apart by type
(``wire.Link``). No message has a field that describes a tensor: the link finds
the tensors in a message itself.

A request is three conversations, one inside the next:

* the request: the host sends `Payload`; the runner answers `End` or `Failed`;
* a run, once for each call of the model: the runner sends `Interleave`; the
  host answers `Done`;
* an exchange with one worker: the host sends `Resume`; the runner answers with
  the worker's next `Park`, or with `Stop`.

A worker that needs something only the host can do parks on a `Control` request
in place of a location. The host answers it with a `Reply` and the exchange goes
on. `Print` and `CacheHit` answer nothing and can arrive at any point.

A backward pass is a `Backward` request. While the host runs its half it sends
a `GradRequest` for each tensor of the runner's it reaches, and the runner
answers each with a `GradReply` (``autograd.py``).

Imports nothing from nnsight or torch, so a test can script either end.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

# ------------------------------------------------------------------ host -> runner


@dataclass
class Payload:
    """The request. The first message; starts the block.

    ``dtype`` is the model's, sent because the runner has no loaded model to ask.
    ``env`` is the request's environment, applied to the runner's meta model so
    its tree matches the host's. ``gpu_mem_bytes_by_id`` is how much of each card
    the runner may allocate.
    """

    blob: bytes
    compress: bool
    dtype: str
    env: Optional[dict] = None
    gpu_mem_bytes_by_id: Dict[int, int] = field(default_factory=dict)


@dataclass
class Resume:
    """Switch a worker in: the answer to a park on a model location.

    ``args`` is ``(value,)`` for a read and ``()`` for a swap or a skip. ``pin``
    is the host's ``tracer.iter`` pin for the worker, which the runner adopts so
    that both ends relax it together.
    """

    worker: int
    args: tuple
    pin: Optional[int]


@dataclass
class Reply:
    """Switch a worker in: the answer to a `Control` request or a barrier park.

    Unlike `Resume` it carries no pin. Neither kind of park sent one, and the
    worker may have moved its own since its last model park (a ``tracer.iter``
    step), so the runner leaves the worker's pin as it is (#296).

    It also answers a `Call`, a `Devices` or a `Backward` sent between two
    traces, where there is no worker and ``worker`` is None.
    """

    worker: Optional[int]
    args: tuple = ()


class Dangling(enum.Enum):
    """Why a worker was still parked when the run ended."""

    #: The model ran past the location: ``OutOfOrderError`` in the worker.
    OUT_OF_ORDER = "out of order"
    #: A ``tracer.iter`` loop outran the model: unwound with a warning.
    ITER = "iter"
    #: Fewer blocks reached a barrier than it waits for: ``ValueError``.
    BARRIER = "barrier"


@dataclass
class Throw:
    """The run ended with this worker parked on ``requester``. No reply."""

    worker: int
    requester: str
    kind: Dangling


@dataclass
class CacheHit:
    """One value for a ``tracer.cache()`` that lives in the runner. No reply."""

    cache: int
    path: str
    key: str
    value: Any


@dataclass
class Done:
    """The call of the model returned ``result``. Ends a run."""

    result: Any


@dataclass
class GradRequest:
    """The host's backward reached the tensor the runner sent under ``ident``,
    and ``grad`` is the gradient that arrived there. Answered by `GradReply`."""

    ident: int
    grad: Any


# ------------------------------------------------------------------ runner -> host


@dataclass
class Interleave:
    """Run the model's method ``fn``, interleaved with this trace's workers.

    ``parks`` holds each worker's first park and ``batch_groups`` its rows of
    the batch. ``invokes`` are the raw inputs of each invoke, which the host's
    tokenizer assembles. ``kwargs`` are the call's own.
    """

    fn: str
    parks: list
    batch_groups: list
    invokes: list
    kwargs: dict


@dataclass
class Park:
    """Where a worker waits next, in answer to `Resume` or `Reply`.

    ``pending`` is nnsight's ``Pending`` for a model location or a barrier, a
    `Control` request, or ``None`` when the worker has finished. A ``Pending``
    carries the worker's pin in its ``iteration`` field: the host owns the
    count of visits and resolves the occurrence.
    """

    worker: int
    pending: Any


@dataclass
class Stop:
    """A worker called ``tracer.stop()``: unwind the model. Sent in place of a `Park`."""


@dataclass
class GradReply:
    """The runner took a `GradRequest`'s gradient back through its own graph.
    ``grads`` maps the id of each tensor the gradient reached to what arrived
    there."""

    grads: dict


@dataclass
class Print:
    """One line the block wrote to stdout or stderr."""

    text: str


@dataclass
class End:
    """The block finished. ``saved`` is the ``torch.save`` of what it kept."""

    saved: bytes
    deserialize_ms: Optional[float] = None


@dataclass
class Failed:
    """The block raised. ``text`` is the traceback, formatted in the runner
    because tracebacks do not survive the socket. ``cause_type`` is the name of
    the exception's class, which telemetry records (#280)."""

    text: str
    cause_type: Optional[str] = None


# ------------------------------------------------------------------ control requests


class Control:
    """A park that asks the host for something, in place of a model location.

    A worker parks on one the way it parks on a location, and it rides in
    `Park`. The three attributes are the ones nnsight's interleaver reads from
    any park, set so that a request never matches a location.
    """

    event = provider = iteration = None


@dataclass
class Source(Control):
    """Instrument the module at ``path`` and describe its forward, for ``.source``.

    ``path`` may be the path of an operation instead
    (``...attn.source.attention_interface_1``). That arms the host to describe
    the function the operation calls when the forward reaches it (#281).
    """

    path: str


@dataclass
class Call(Control):
    """Run the module at ``path`` on these arguments; the reply is its output (#295).

    Sent as a park from inside a trace, and as a message of its own between
    traces, where the host answers with a `Reply`.
    """

    path: str
    hook: bool
    args: tuple
    kwargs: dict


@dataclass
class Devices(Control):
    """Where the parameters of the module at ``path`` are; the reply is its
    ``(device, devices)``.

    Sent as a park from inside a trace, and as a message of its own between
    traces, where the host answers with a `Reply`.
    """

    path: str


@dataclass
class Observe(Control):
    """Watch the forward for a ``tracer.cache()``. Each value the cache keeps
    comes back as a `CacheHit`."""

    cache: int
    config: dict


@dataclass
class Backward(Control):
    """Run the host's half of a backward pass the block started.

    ``grads`` maps the id of each tensor the runner's half reached to the
    gradient that arrived there. For ``with loss.backward():``, ``worker`` is
    the id of the worker that runs the block and ``first`` is its first park;
    for a plain ``backward()`` both are None. The reply is the gradients the
    host's leaves collected, by id.

    Sent as a park from inside a trace, and as a message of its own between
    traces, where the host answers with a `Reply`.
    """

    grads: dict
    retain_graph: Optional[bool] = None
    worker: Optional[int] = None
    first: Any = None
