"""What the host does for each control request a worker parks on.

A worker that needs something only the host can do parks on a
``messages.Control`` request in place of a model location. The proxy for that
worker looks the request's type up in `HANDLERS`, calls the handler, and sends
what it returns back in a ``Reply`` (``MediatorProxy.settle_control``).

So a new kind of request is three things: its class in ``messages.py``, a
handler here, and the park in the runner.

A handler takes ``(driver, proxy, request)``: the ``SandboxDriver`` running the
model, the ``MediatorProxy`` of the worker that asked, and the request.
"""

from __future__ import annotations

import torch

from nnsight.intervention.cache import Cache
from nnsight.intervention.interleaver import Interleaver

from .autograd import STALE, autograd_backward
from .messages import (
    Backward,
    CacheHit,
    Call,
    Dangling,
    Devices,
    Observe,
    Source,
    Throw,
)

#: The handler for each type of control request.
HANDLERS: dict = {}


def control(kind):
    """Register the function below as the handler for requests of type ``kind``."""

    def register(handler):
        HANDLERS[kind] = handler
        return handler

    return register


# ------------------------------------------------------------------ .source


def envoy_at(model, path: str):
    """The envoy at a dotted ``path`` (``model.transformer.h.0.mlp``); numeric
    parts index a ModuleList child."""
    envoy = model
    for part in path.split(".")[1:]:  # drop the leading root ("model")
        envoy = envoy[int(part)] if part.isdigit() else getattr(envoy, part)
    return envoy


def describe(compiled) -> dict:
    """The picklable description of a ``Compiled``: the operation names, each
    one's line, and the forward's source text — what a runner builds an
    ``IPCSource`` from. Everything else on ``Compiled`` stays host-side; its
    ``code`` is a code object and does not pickle."""
    return {
        "names": list(compiled.names),
        "lines": dict(compiled.lines),
        "source": compiled.source,
    }


@control(Source)
def source(driver, proxy, request):
    """Source-instrument the module at ``request.path`` (idempotent)
    and describe it for the runner — the runner's IPCSource asks for this
    because instrumenting its own copy would instrument nothing: the forward
    runs here. ``None`` when the ``forward`` can't be sourced, so the runner
    reports it like the local path would.

    Returns the :func:`describe` of the ``Compiled`` — what the runner's
    ``IPCSource`` builds its ``SourceEnvoy``s from.

    ``path`` can also be a **nested op path** (``...attn.source.
    attention_interface_1``): recursive ``.source``, where the drilled-into
    callable is a live value the forward resolves at run time, so there is
    nothing to describe yet. Arming ``interleaver.sourced[path] = None`` is
    what makes ``run_op`` serve that callable at ``{path}.fn`` when the op
    fires (the base ``SourceEnvoy.source`` marks the same ``None``; see
    nnsight ``intervention/source.py``) — a serve
    :func:`serve_recursive_source` intercepts, so the description crosses
    then instead of now. The reply here is ``None`` — and ``envoy_at``
    could not walk a ``.source`` segment anyway. The enclosing module's
    source is (re)installed first so the op fires at all; installing it is
    idempotent, and it cannot fail here — reaching a ``SourceEnvoy``
    already installed it.
    """
    from nnsight.intervention.source import SourceNotAvailable, install_source

    path = request.path
    module_path, _, _ = path.partition(".source.")
    try:
        compiled = install_source(envoy_at(driver.model, module_path))
    except SourceNotAvailable:
        return None
    if module_path != path:
        driver.model.interleaver.sourced.setdefault(path, None)
        driver.armed.add(path)
        return None
    return describe(compiled)


def serve_recursive_source(interleaver, path: str, fn):
    """The value to serve at an armed op ``path``'s ``{path}.fn`` park: a
    *description* of the live callable ``fn``, never the callable itself
    (#312) — the host half of recursive ``.source``.

    Called from ``MediatorProxy.switch`` at the one moment the callable
    exists on this side: ``run_op`` reached the drilled-into op and is
    serving it over ``{path}.fn`` to the runner's parked worker. The
    classification is the base ``SourceEnvoy.source``'s, run here against
    the live value: a submodule target or an assignment serves a
    ``SourceNotAvailable`` with the base wording (kept in this one place), a
    callable with no Python source serves the one ``instrument`` raised —
    and nothing is built, so the forward runs
    the original callable while the runner raises from the user's frame.
    Otherwise the instrumented copy lands in ``interleaver.sourced[path]``
    before the handle returns, which is what makes ``run_op`` pick it up —
    its inner operations then fire under ``{path}.source.*``, ordinary
    locations the proxies serve — and the reply is the same shape the
    one-level reply to a `Source` request uses, from which the runner builds another
    ``IPCSource``. A second worker drilling the same path at the same fire
    is served the already-built copy's description. A ``.fn`` park that was
    never armed is some other read whose path happens to end in ``.fn``:
    served verbatim.
    """
    from nnsight.intervention.source import (
        SourceNotAvailable,
        bind,
        instrument,
        make_op,
    )

    if path not in interleaver.sourced:
        return fn  # not an armed recursive-source request: serve verbatim
    if interleaver.sourced[path] is None:
        name = path.rsplit(".", 1)[-1]
        if isinstance(fn, torch.nn.Module):
            return SourceNotAvailable(
                f"{name!r} calls a submodule; call `.source` on that "
                f"submodule directly instead of drilling into the call"
            )
        if fn is bind:
            return SourceNotAvailable(
                f"{name!r} is an assignment, not a call; there is no "
                f"function to drill into"
            )
        try:
            interleaver.sourced[path] = instrument(
                fn,
                make_op(
                    lambda: (interleaver, path)
                    if interleaver.interleaving
                    else (None, None)
                ),
            )
        except SourceNotAvailable as error:  # a builtin/C target
            return error
    return describe(interleaver.sourced[path][1])


# ------------------------------------------------------------------ an ad-hoc module call


@control(Call)
def call(driver, proxy, request):
    """Run the module at ``request.path`` ad hoc and return its output — the host
    side of the runner's ``IPCEnvoy.__call__`` (an ad-hoc module call, e.g. the
    logit lens, where the module lives here).

    Defers to ``Envoy.__call__`` instead of picking a callable itself,
    because the base call owns the occurrence semantics: ``hook=False`` runs
    the module the ordinary way with the trace stood down for the duration,
    so nothing is served and no occurrence is spent for the module *or
    anything under it* — a hand-rolled ``_module.forward(...)`` with
    ``interleaving`` still on let the controllers count the ad-hoc visit and
    steal the real occurrence, so a later read of the module's real
    ``.output`` raised ``OutOfOrderError`` (#295) — and the module's own
    runtime wrappers still fire.
    ``hook=True`` lets the trace watch the call, for a module attached to
    the tree rather than one the forward already runs. The host's ``Envoy``
    is the real, unpatched class (the IPC patches load only in the runner),
    so this is the trusted path's behavior by construction.

    ``proxy`` is None for a call between traces. Nothing is interleaving
    there, so the module runs the ordinary way whatever ``hook`` is."""
    return envoy_at(driver.model, request.path)(
        *request.args, hook=request.hook, **request.kwargs
    )


# ------------------------------------------------------------------ .device


@control(Devices)
def devices(driver, proxy, request):
    """The ``device`` and ``devices`` of the module at ``request.path``."""
    envoy = envoy_at(driver.model, request.path)
    return envoy.device, envoy.devices


# ------------------------------------------------------------------ tracer.cache()


class ShippingCache(Cache):
    """A ``tracer.cache()`` observed on the host on the runner's behalf.

    Reuses :class:`~nnsight.intervention.cache.Cache`'s filtering and transform (via
    ``observe`` / ``_record``), but ships each kept value to the runner as a
    ``CacheHit`` instead of storing it — the runner's real Cache does the storing.
    Attached to a proxy's ``caches`` so ``Interleaver.handle`` feeds it every
    location the forward reaches, narrowed to that worker's rows.
    """

    def __init__(self, cache_id, link, config, model=None) -> None:
        targets = config["targets"]
        super().__init__(
            # The host's model, not None. `Cache.subscriptions` reads every
            # module's path off it when the cache names no explicit targets —
            # which is what a bare `tracer.cache()` asks for — so without it the
            # run dies in `Interleaver.__enter__` with 'NoneType' object has no
            # attribute 'modules'. The runner cannot supply one: its copy is on
            # meta and the forward runs here.
            model,
            modules=list(targets) if targets is not None else None,
            device=config["device"],
            dtype=config["dtype"],
            detach=config["detach"],
            include_output=config["include_output"],
            include_inputs=config["include_inputs"],
        )
        self._cache_id = cache_id
        self._link = link

    def _record(self, path, key, value):
        self._link.send(CacheHit(self._cache_id, path, key, value))


@control(Observe)
def observe(driver, proxy, request):
    """Attach a `ShippingCache` to the worker's proxy, so that the worker's
    ``tracer.cache()`` in the runner fills from the forward that runs here."""
    proxy.caches.append(
        ShippingCache(request.cache, proxy.link, request.config, driver.model)
    )


# ------------------------------------------------------------------ a backward pass


@control(Backward)
def backward(driver, proxy, request):
    """Run the host's half of a backward pass the block started.

    The runner has taken the loss back to where its graph meets the host's, and
    ``request.grads`` is what arrived at each of those tensors. One backward
    from them covers the rest: each ``FromRunner`` it reaches asks the runner
    for the gradients on its side (``autograd.py``).

    A ``with loss.backward():`` block runs in the runner as one more worker
    (``request.worker``), and a proxy on this handler's own interleaver drives
    it: a park on ``grad.{id}`` hooks that tensor (``HostGraph.watch``), and
    the hook hands the block the gradient when the backward gets there.

    Returns the gradients the host's leaves collected, by id, which the runner
    adds to its own. A gradient for a tensor of a trace that has ended has
    nowhere to go: the refusal is returned for the runner to raise from the
    block's own frame. ``proxy`` is None for a backward between traces.
    """
    from .driver import MediatorProxy  # driver imports this module

    graph = driver.graph
    interleaver = Interleaver()
    hooks: list = []
    graph.watching = (interleaver, hooks, set())
    try:
        try:
            roots = [graph.lookup(ident) for ident in request.grads]
        except KeyError:
            return NotImplementedError(STALE)
        block = None
        if request.worker is not None:
            block = MediatorProxy(request.worker, driver.link, driver, request.first)
            interleaver.mediators = [block]
            block.settle_control()
        # On one thread, as nnsight's own backward tracer runs it: a hook and a
        # `FromRunner` each talk to the runner over the one socket.
        with interleaver, torch.autograd.set_multithreading_enabled(False):
            if roots:
                autograd_backward(
                    roots, list(request.grads.values()), retain_graph=request.retain_graph
                )
        if block is not None and block.alive:
            driver.link.send(Throw(block.id, str(block.pending), Dangling.OUT_OF_ORDER))
    finally:
        for handle in hooks:
            handle.remove()
        graph.watching = None
        interleaver.mediators = []
        # Taken off the leaves even when the pass failed, so that a later one
        # does not count them twice.
        grads = graph.take()
    return grads


# ------------------------------------------------------------------ the model's own memory


def kept_by(module) -> frozenset:
    """Where each parameter and buffer of ``module`` stores its values.

    These are the tensors that outlive a request. The runner is never handed
    one: the link sends a clone of any tensor stored at one of these addresses
    (``wire.Link.kept``), so nothing a block does to it reaches the model. The
    set holds storage addresses and not the tensors, because a slice or a
    transpose of a weight is a different tensor over the same storage.
    """
    return frozenset(
        tensor.untyped_storage().data_ptr()
        for tensor in (*module.parameters(), *module.buffers())
    )
