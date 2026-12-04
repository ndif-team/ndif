"""Replacements for the nnsight and torch methods that assume the model is here.

In the runner the model is weightless and the forward runs on the host, so the
methods a block reaches the model through are replaced by ones that go over the
socket: a model call becomes an ``Interleave`` message, a park goes to the host
untagged, and ``.source``, ``.device``, an ad-hoc module call, ``tracer.cache()``
and ``tracer.barrier()`` park on a request the host answers. A backward pass runs
its own half here and asks the host for the rest (``autograd.py``).

Importing this module changes nothing. `install` applies the replacements, for
the whole process, and ``runner.py`` calls it once before it serves. Nothing on
the host may call it: there it would turn the real model's ``interleave`` into
one that sends to a socket.
"""

import torch
from greenlet import getcurrent

from nnsight.intervention.backward import BackwardTracer
from nnsight.intervention.barrier import Barrier
from nnsight.intervention.envoy import Envoy
from nnsight.intervention.interleaver import (
    EarlyStopException,
    Event,
    Mediator,
    Pending,
)
from nnsight.intervention.source import SourceEnvoy, SourceNotAvailable
from nnsight.intervention.tracer import InterleavingTracer
from nnsight.tracing.tracer import WithBlockNotFoundError, push_result

from .autograd import RunnerGraph
from .messages import Backward, Call, Devices, Interleave, Observe, Reply, Source
from .meta import PERSISTENT_OBJECTS

#: The gradient graph of the request this process is running (`serve`).
GRAPH: "RunnerGraph | None" = None


def serve(link) -> None:
    """Start a request on ``link``: every replacement below talks to this one."""
    global GRAPH
    GRAPH = RunnerGraph(link)


def ipc_event(cls, event, location, *rest):
    """Park by handing the host the raw location + current pin, unresolved.

    The base ``Mediator.event`` resolves the occurrence here from the worker's own
    counter. In the split the host owns that counter (one proxy per worker), so a
    park carries the pin and the host resolves and matches it. ``pin`` is the
    worker's ``tracer.iter`` pointer (or None).

    The park is a ``Pending`` rather than a plain tuple because the interleaver
    reads it by name — ``Interleaver._reindex_parked`` builds the parked set from
    ``pending.provider``, and ``Mediator.handle`` matches on ``.provider`` and
    ``.iteration``. A bare tuple carries the same values in the same order and
    still fails on the attribute access.
    """
    worker = getcurrent()
    return worker.parent.switch(
        Pending(event, location, worker.mediator().iteration, *rest)
    )


def ipc_barrier(self):
    """``barrier()`` in a worker: park the arrival for the host to count.

    The base ``Barrier.__call__`` counts arrivals in its own ``_waiting`` list
    and the last one releases the others by switching them directly — all
    inside this process, where the host cannot see it. A released worker's next
    park was stashed on its own mediator (base ``Barrier`` assigns
    ``other.pending``) but never crossed the socket, so the host proxy kept the
    stale barrier park, every post-barrier read went unserved, and the worker's
    saves were silently dropped at the end of the run (#294).

    So in the runner *every* arrival parks over the socket instead, carrying
    what the host needs to do the counting itself (``driver.barrier_arrival``):
    the barrier's identity (``id`` is stable for the request — one Barrier
    object, built by the trace body, shared by its blocks) and the ``n`` it was
    built with. No pin rides along — base ``Mediator.barrier`` carries none
    either — and no release happens here: the host resumes each waiter once the
    round is full, and a resumed worker simply returns from this switch.
    """
    # The same outside-a-trace error the base raises on its _waiting append.
    Mediator.current("tracer.barrier()")
    getcurrent().parent.switch(
        Pending(Event.BARRIER, f"barrier:{id(self)}", None, self.n)
    )


class IPCEnvoy(Envoy):
    """An Envoy that runs the forward pass on the host and interleaves over IPC."""

    def interleave(self, fn, *args, batcher=None, **kwargs):
        # fn is the wrapper method to run on the host (e.g. _call / generate); send
        # its name, not the (unpicklable-here) bound method.
        fn_name = fn if isinstance(fn, str) else fn.__name__
        # The trace's per-invoke interventions are already mediators on this
        # interleaver; run registered edits first — prepend them, mirroring the base
        # Envoy so an edit's swap lands before a trace read this run.
        self.interleaver.mediators[:0] = self._edits
        result = None
        try:
            with self.interleaver:
                # Workers are parked on their first locations; ship each one's park
                # so the host builds a proxy per worker. The per-invoke inputs ride
                # along as raw `invokes` — the pipeline/tokenizer that assemble them
                # into model inputs live on the host, not in this process — then
                # serve the run. Dangling workers are surfaced by the host (Throw).
                mediators = self.interleaver.mediators
                parks = [mediator.pending for mediator in mediators]
                # Each worker's row range in the combined batch, so the host can
                # narrow a read to just that invoke's rows (None = whole batch: an
                # edit or empty invoke).
                batch_groups = [mediator.batch_group for mediator in mediators]
                invokes = batcher.invokes if batcher is not None else []
                self.interleaver.link.send(
                    Interleave(fn_name, parks, batch_groups, invokes, kwargs)
                )
                result = self.interleaver.pump()
        except EarlyStopException:
            pass
        finally:
            self.interleaver.cancel()
            # The graphs behind what this trace gave the model go with it.
            GRAPH.end_trace()
        return result

    def __call__(self, *args, hook=False, **kwargs):
        """An ad-hoc module call, e.g. the logit lens: the host runs the module.

        The module's weights are on the host, so the call is a `Call` request
        carrying the inputs. The host runs the module (``controls.call``) and
        answers with its output. ``hook`` goes to the host's ``Envoy.__call__``
        and means what it does there: False runs the module with the trace
        stood down, True lets the trace watch the call.

        Inside a trace the request is a park, like any other the host answers.
        Between two traces of a session there is no worker to park, and it is a
        message of its own.
        """
        request = Call(self.path, hook, args, kwargs)
        try:
            Mediator.current("a module call")
        except ValueError:
            (answer,) = self.interleaver.link.request(request, Reply).args
            return answer
        return getcurrent().parent.switch(request)


class IPCSource:
    """A ``.source`` in the runner, where the forward that fires lives on the host.

    The base :class:`~nnsight.intervention.source.Source` reads the operation
    names, lines and text off its own ``Compiled``. The runner never has one —
    the host instruments the forward that actually runs — so an ``IPCSource`` is
    built from the host's *description* of it instead: the names, the source
    text, and the line each operation sits on (``None`` when the forward can't
    be sourced). A module's ``.source`` gets the description in the reply to
    its ``Source`` request (``controls.source``); a recursive drill gets the same
    shape served at ``{path}.fn`` (see :func:`ipc_recursive_source`). Each
    ``source.<op>`` is then just a location the interleaver serves, exactly
    like a module ``.output``.
    """

    def __init__(self, envoy: Envoy, path: str, described: "dict | None") -> None:
        self._envoy = envoy
        self._prefix = f"{path}.source"
        if described is None:
            self._names = None
            self._source = ""
            self._lines = {}
        else:
            self._names = described["names"]
            self._source = described["source"]
            self._lines = described["lines"]

    @property
    def names(self) -> tuple:
        # The base Source exposes `.names`; mirror it so a block can list the
        # operations the same way on either path.
        return tuple(self._names or ())

    def __getattr__(self, name: str) -> SourceEnvoy:
        if name.startswith("_"):
            raise AttributeError(name)
        if self._names is not None and name not in self._names:
            available = ", ".join(self._names) or "(none)"
            raise AttributeError(
                f"{self._prefix!r} has no operation {name!r}; available: {available}"
            )
        # A local Source takes the last two off its own Compiled. The runner has
        # no Compiled of the forward that runs, so they came over with the names.
        # They are only read by SourceEnvoy.__repr__, which falls back to the
        # dotted path when the text is empty — so an unsourceable forward still
        # yields a usable envoy.
        return SourceEnvoy(
            self._envoy,
            name,
            f"{self._prefix}.{name}",
            self._source,
            self._lines.get(name, 0),
        )


def ipc_module_source(self: Envoy) -> IPCSource:
    # Round-trip to the host: install source on the module whose forward runs
    # there, and describe it (controls.source).
    described = getcurrent().parent.switch(Source(self.path))
    return IPCSource(self, self.path, described)


# nnsight's own `.device` and `.devices`, read before `install` replaces them.
_original_device = Envoy.device.fget
_original_devices = Envoy.devices.fget


def ipc_devices(self: Envoy) -> tuple:
    """``(device, devices)``: the host module's for the runner's weightless copy
    of it, and nnsight's own for a module the block made."""
    if PERSISTENT_OBJECTS.get(f"Module:{self.path}") is not self._module:
        return _original_device(self), _original_devices(self)
    request = Devices(self.path)
    try:
        Mediator.current(".device")
    except ValueError:
        (answer,) = self.interleaver.link.request(request, Reply).args
        return answer
    return getcurrent().parent.switch(request)


def ipc_recursive_source(self: SourceEnvoy) -> IPCSource:
    """``op.source`` in the runner: drill into a called function recursively.

    The base ``SourceEnvoy.source`` resolves the called function from the live
    value flowing through the call — it marks ``interleaver.sourced[path] =
    None``, parks on ``{path}.fn`` until the op fires and ``run_op`` hands the
    callable over, then builds an instrumented copy for the model to run in its
    place. None of that lands in the right process here: the mark and the build
    must sit on the interleaver whose forward runs — the host's. So the runner
    arms the host with a ``Source`` request carrying the **op path**
    (``controls.source``) and parks on ``{path}.fn`` exactly as the
    base does — but what the host serves at that park is a *description*, never
    the callable (#312): it classifies the live value with base nnsight's own
    checks and builds the instrumented copy into its own ``sourced`` at the
    serve moment (``controls.serve_recursive_source``), then ships either
    the one-level reply shape (names/lines/source) or a ``SourceNotAvailable``
    with the base wording — raised here from this worker's own frame, exactly
    as the trusted path raises it. Recursive source is ``IPCSource`` all the way down.

    The description is memoized in ``sourced`` under the same per-run scope the
    base property uses (cleared on interleaver entry), so a later access this
    run — a ``tracer.iter`` step — doesn't park on an op that already fired.
    """
    try:
        mediator = Mediator.current(f"{self.path}.source")
    except ValueError:
        # Outside a worker there is no trace to resolve the callable from; the
        # base property's wording, for parity with the trusted path.
        raise SourceNotAvailable(
            "recursive `.source` is only available inside a trace"
        ) from None
    # The *entered* interleaver — the run's — not `self.envoy.interleaver`, the
    # unpickling copy.
    interleaver = mediator.interleaver
    if interleaver.sourced.get(self.path) is None:
        getcurrent().parent.switch(Source(self.path))
        described = Mediator.value(f"{self.path}.fn")
        if isinstance(described, SourceNotAvailable):
            raise described
        interleaver.sourced[self.path] = described
    return IPCSource(self.envoy, self.path, interleaver.sourced[self.path])


# nnsight's own `tracer.cache`, read before `install` replaces it.
_original_cache = InterleavingTracer.cache


def ipc_cache(self, *args, **kwargs):
    """``tracer.cache()`` in the runner: its values are produced on the host.

    A cache here would never fill — the forward, and so ``Interleaver.handle``, runs
    on the host. So build the ordinary Cache / CacheView (kept a plain nnsight type,
    so the client can deserialize it), then register it and park on an ``Observe``
    request carrying the filter. The host observes on our behalf and ships each kept
    value back as a ``CacheHit``, which :meth:`IPCInterleaver.record` puts into it.
    """
    view = _original_cache(self, *args, **kwargs)
    cache = view._cache
    interleaver = getcurrent().mediator().interleaver
    cache_id = len(interleaver.caches)
    interleaver.caches[cache_id] = cache
    config = {
        "targets": cache.targets,
        "device": cache.device,
        "dtype": cache.dtype,
        "detach": cache.detach,
        "include_output": cache.include_output,
        "include_inputs": cache.include_inputs,
    }
    getcurrent().parent.switch(Observe(cache_id, config))
    return view


# ------------------------------------------------------------------ backward passes

NO_GRAD_CALL = (
    "torch.autograd.grad is not supported on untrusted requests. Use "
    "loss.backward() and read .grad instead, or ask the maintainers of this "
    "NDIF server for trusted access."
)

NO_HOOK = (
    "On the untrusted path, register_hook() and retain_grad() are not "
    "supported on a value read from the model. Read its gradient in a backward "
    "block instead:\n\n    with loss.backward():\n        grad = act.grad"
)


def refuse_grad(*args, **kwargs):
    # `torch.autograd.grad` returns gradients where `backward` leaves them on
    # leaves, and run here it would see the runner's half of the graph only.
    raise NotImplementedError(NO_GRAD_CALL)


def refuse_on_reads(original):
    """``original``, a method of ``torch.Tensor``, refused on a value read from
    the model. Its hook would be on the runner's tensor, where the model's
    gradient never arrives, so it would silently not run."""

    def method(tensor, *args, **kwargs):
        if GRAPH is not None and GRAPH.link.held(tensor) is not None:
            raise NotImplementedError(NO_HOOK)
        return original(tensor, *args, **kwargs)

    return method


def grad_property():
    """``Tensor.grad`` while a backward block runs.

    The gradient of a tensor the model has is on the host, so reading or
    assigning ``.grad`` parks on ``grad.{id}`` and the host serves it when its
    backward gets there. That is one exchange. A tensor that never left the
    runner has its whole gradient only when the pass is over.
    """

    def location(tensor) -> str:
        ident = GRAPH.position(tensor)
        if ident is None:
            raise NotImplementedError(
                "On the untrusted path, inside a `with loss.backward():` block, "
                "`.grad` is served only for values the model has: ones read from "
                "it or given to it. Read this tensor's `.grad` after the block."
            )
        if not tensor.requires_grad:
            # What torch says in process, where nnsight puts a hook on the tensor.
            raise RuntimeError(
                "cannot register a hook on a tensor that doesn't require gradient"
            )
        return f"grad.{ident}"

    def getter(tensor):
        return Mediator.value(location(tensor))

    def setter(tensor, value):
        Mediator.swap(location(tensor), value)

    return property(getter, setter)


class IPCBackwardTracer(BackwardTracer):
    """``with loss.backward():`` in the runner. The block runs as one more
    worker of the trace, which the host drives while its backward runs."""

    def execute(self, code) -> None:
        frame = self.info.frame
        block = Mediator(code, frame.f_globals, dict(frame.f_locals))
        run_backward(self.tensor, *self.args, block=block, **self.kwargs)
        push_result(frame, block.lcls)


def run_backward(
    tensor, gradient=None, retain_graph=None, create_graph=False, inputs=None, block=None
):
    """A backward pass the block started: the runner's half, then the host's.

    The runner's half ends where its graph meets the host's
    (``RunnerGraph.through``). The rest is a `Backward` request: the host runs
    one backward from those tensors, calling back for the gradients of anything
    the block gave the model, and drives ``block`` if there is one. It answers
    with what its leaves collected, which is added to the runner's.

    Inside a trace the request is a park, like any other the host answers.
    Between two traces of a session there is no worker to park, and it is a
    message of its own.
    """
    if create_graph or inputs is not None:
        raise NotImplementedError(
            "`create_graph` and `inputs` are not supported on the untrusted path."
        )
    try:
        worker = Mediator.current("backward()")
    except ValueError:
        worker = None
    if block is not None and worker is None:
        raise NotImplementedError(
            "`with loss.backward():` outside a trace is not supported on the "
            "untrusted path."
        )
    graph = GRAPH
    if graph.running:
        raise NotImplementedError(
            "On the untrusted path, a backward cannot start inside a "
            "`with loss.backward():` block."
        )
    reached = graph.through([tensor], None if gradient is None else [gradient])
    for ident in reached:
        graph.check(ident)
    if not reached and block is None:
        return  # nothing of the model's is behind this tensor
    index = first = None
    original = torch.Tensor.grad
    graph.running = True
    try:
        if block is not None:
            interleaver = worker.interleaver
            index = len(interleaver.mediators)
            interleaver.mediators.append(block)
            torch.Tensor.grad = grad_property()
            # To its first park, which rides in the request.
            block.start(interleaver)
            first = block.pending
        request = Backward(reached, retain_graph, index, first)
        if worker is not None:
            answer = getcurrent().parent.switch(request)
        else:
            (answer,) = graph.link.request(request, Reply).args
        if isinstance(answer, Exception):
            raise answer
        graph.restore(answer)
    finally:
        torch.Tensor.grad = original
        graph.running = False


def ipc_backward(tensor, *args, **kwargs):
    """``Tensor.backward`` in the runner: a tracer when it opens a ``with``
    block, and `run_backward` when it is a plain call."""
    tracer = IPCBackwardTracer(tensor, None, *args, **kwargs)
    try:
        tracer.capture()
    except WithBlockNotFoundError:
        pass
    else:
        return tracer
    # Outside the `except`, so that an error from the backward is not chained
    # to nnsight's WithBlockNotFoundError.
    return run_backward(tensor, *args, **kwargs)


def ipc_autograd_backward(tensors, grad_tensors=None, retain_graph=None, **kwargs):
    """``torch.autograd.backward`` in the runner, routed like ``Tensor.backward``."""
    if isinstance(tensors, torch.Tensor):
        tensors = [tensors]
        grad_tensors = None if grad_tensors is None else [grad_tensors]
    if len(tensors) != 1:
        raise NotImplementedError(
            "On the untrusted path, a backward starts from one tensor at a time."
        )
    return run_backward(
        tensors[0], None if grad_tensors is None else grad_tensors[0], retain_graph, **kwargs
    )


def install() -> None:
    """Apply the replacements to nnsight and torch, for this whole process."""
    # Every mediator in this process is a worker whose parent lives on the host,
    # so park untagged.
    Mediator.event = classmethod(ipc_event)
    Barrier.__call__ = ipc_barrier
    SourceEnvoy.source = property(ipc_recursive_source)
    # Patch the whole IPCEnvoy class onto the base Envoy. The tracer's root is a
    # model wrapper (TransformersModel -> ... -> Envoy) that inherits interleave
    # from the base, so rebinding this module's Envoy name wouldn't reach it — the
    # overrides have to land on the base class every envoy shares.
    for name, member in vars(IPCEnvoy).items():
        if callable(member) and name in vars(Envoy):
            setattr(Envoy, name, member)
    # `.source` is a property (not caught by the callable patch above): route it
    # to the host-backed IPCSource so source ops work without a local module.
    Envoy.source = property(ipc_module_source)
    Envoy.device = property(lambda self: ipc_devices(self)[0])
    Envoy.devices = property(lambda self: ipc_devices(self)[1])
    InterleavingTracer.cache = ipc_cache
    # `Tensor.backward` is where nnsight's `with loss.backward():` starts too, so
    # this replaces nnsight's patch as well. Two distinct functions for the two
    # in `torch.autograd`: torch._dynamo keys its rules by object, gives
    # `backward` and `grad` different ones, and asserts when one object turns
    # up under both. transformers imports dynamo mid-request.
    torch.Tensor.backward = ipc_backward
    torch.autograd.backward = ipc_autograd_backward
    torch.autograd.grad = refuse_grad
    torch.Tensor.register_hook = refuse_on_reads(torch.Tensor.register_hook)
    torch.Tensor.retain_grad = refuse_on_reads(torch.Tensor.retain_grad)
