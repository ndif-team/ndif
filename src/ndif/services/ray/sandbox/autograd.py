"""Gradients across the socket.

The model's forward runs on the host and the block runs in the runner, so one
computation graph is in two processes. Sharing a tensor's memory shares none of
its graph: each process records only its own operations. The two halves are
joined where tensors cross, by the id each crossing has in the link's table
(``wire.Link``).

**In the runner**, a tensor that crosses and requires grad gets a `Boundary`
attached in place. A gradient that arrives at a boundary belongs to the host,
so the runner's backward stops there and reports it:

* a value read from the model, when the host's tensor requires grad;
* a value the block edited in place and so gave back to the model.

A tensor the block made and sent to the model (a swap, a module call's
argument) is kept as it is, with the ids its graph reaches. A read the block
called ``requires_grad_()`` on is a leaf in both processes.

**On the host**, a tensor that arrives with a graph behind it gets a
`FromRunner` attached in place. Its backward sends the gradient to the runner
(`GradRequest`), which takes it through its own graph, stopping at boundaries,
and answers with what arrived at each (`GradReply`).

**A backward pass** starts in the runner: it runs its own half to the
boundaries and sends what arrived there (`Backward`). The host then runs one
backward from those tensors, calling back into the runner at each `FromRunner`.
One pass on the host, and not turns between the two, because a host tensor
whose gradient arrives along two paths would show half of it inside a
``with loss.backward():`` block. The gradients of leaves are totalled in the
runner, where the block reads ``.grad``.

**When a trace ends**, the runner drops the graphs behind the tensors it sent
in that trace, and the host drops the tensors it attached. A later backward can
still reach a value read in an earlier trace. One that would have to go through
an earlier trace's edit is refused (`STALE`).

Refused in the runner, each with a message: ``torch.autograd.grad``,
``create_graph``, ``inputs=``, a backward from several tensors, a backward
inside a backward block, a backward block outside a trace, ``register_hook``
and ``retain_grad()`` on a value read from the model, a gradient of one of the
model's weights, and the two cases at the end of this module's constants.
"""

from __future__ import annotations

import functools

import torch

from .messages import GradReply, GradRequest

# torch's own, read before ``adapters.install`` replaces them in the runner.
autograd_backward = torch.autograd.backward
GRAD = torch.Tensor.grad

STALE = (
    "On the untrusted path, a backward pass cannot go through an edit the block "
    "made in an earlier trace: when a trace ends, the graph behind the values "
    "the block gave the model in it is released. A value read in an earlier "
    "trace can still be reached. Give the model the value and call backward() "
    "in the same trace."
)

EDITED = (
    "On the untrusted path, a gradient cannot reach a value read from the model "
    "as it was before a later in-place edit of it. Compute from the value after "
    "the edit, or assign a new tensor to the location instead of editing the "
    "value in place."
)

WEIGHT = (
    "Gradients of the model's own weights are not available on untrusted "
    "requests: the block is handed a copy of a weight, never the weight. Ask "
    "the maintainers of this NDIF server for trusted access."
)


# ---------------------------------------------------------------------- runner


class Boundary(torch.autograd.Function):
    """Where a tensor crossed, in the runner's graph. Attached in place, so the
    tensor keeps its memory and can still be edited in place.

    A gradient that arrives here is reported to the host and goes no further.
    The second output is a way back in: a backward from it sends the gradient
    the host returned for this id on into the tensor's earlier history.
    """

    @staticmethod
    def forward(ctx, tensor, anchor, graph, ident):
        ctx.graph, ctx.ident = graph, ident
        # The node keeps the memory, and so the host's tensor, for as long as a
        # gradient can still arrive here. The block's own handle on the tensor
        # can go long before that.
        ctx.storage = tensor.untyped_storage()
        ctx.set_materialize_grads(False)
        ctx.mark_dirty(tensor)
        return tensor, anchor.new_zeros(())

    @staticmethod
    def backward(ctx, grad, entered):
        graph = ctx.graph
        if grad is not None:
            graph.reached[ctx.ident] = grad
        onward = graph.arriving.pop(ctx.ident) if entered is not None else None
        return onward, None, None, None


class RunnerGraph:
    """The runner's half: what it knows about the tensors of one link."""

    def __init__(self, link) -> None:
        self.link = link
        link.graph = self
        link.always[GradRequest] = self.answer
        # An input that requires grad, so a boundary on a tensor with no
        # history is still part of the graph.
        self.anchor = torch.zeros((), requires_grad=True)
        #: read id -> its version counter when its graph was last sent or received.
        self.version: dict = {}
        #: read id -> the id of the same tensor after an in-place edit of it.
        self.moved: dict = {}
        #: read ids the host has been told the block called requires_grad_() on.
        self.leaves: set = set()
        #: read ids that are copies of the model's weights.
        self.weights: set = set()
        #: The ids the host can find this trace, beyond the reads it keeps:
        #: id -> ``(what a `GradRequest` for it starts from, whether that is a
        #: boundary's way in)``, or None for a tensor the host sent.
        self.sent: dict = {}
        #: id(tensor) -> id, for the tensors in `sent`.
        self.ids: dict = {}
        #: What one pass through this graph left at its boundaries.
        self.reached: dict = {}
        #: id -> a gradient from the host on its way in through a boundary.
        self.arriving: dict = {}
        #: Whether a backward this graph started is running on the host.
        self.running = False

    # -- tensors crossing

    def incoming(self, tensor, ident, grad, same):
        if same is not None:
            return tensor  # one of the runner's own, back again
        if grad == "weight":
            self.weights.add(ident)
        elif grad:
            with torch.enable_grad():
                Boundary.apply(tensor, self.anchor, self, ident)
            if ident in self.link.theirs:
                self.version[ident] = tensor._version
            else:
                self.sent[ident] = None
        return tensor

    def changed(self) -> list:
        """The reads whose graph the host does not know about yet: one the block
        called ``requires_grad_()`` on, or edited in place with a value that
        requires grad. Sent with the next message, at whatever point the block
        did it."""
        found = []
        for ident, (ref, _) in self.link.theirs.items():
            tensor = ref()
            if tensor is None or not tensor.requires_grad:
                continue
            if tensor.is_leaf:
                if ident not in self.leaves:
                    found.append(tensor)
            elif tensor._version != self.version.get(ident):
                found.append(tensor)
        return found

    def outgoing(self, tensor, ident, same):
        """What the host has to know about ``tensor``'s graph: None, ``"leaf"``,
        or the ids its graph reaches."""
        if not tensor.requires_grad:
            return None
        if same is None:
            reaches = self.reaches(tensor)
            self.sent[ident] = (tensor, False)
            self.ids[id(tensor)] = ident
            return reaches
        # Each is noted as told before anything here can raise, so that the
        # message that reports the error does not raise it again (`changed`).
        if tensor.is_leaf:
            if same in self.leaves:
                return None
            self.leaves.add(same)
            if same in self.weights:
                raise NotImplementedError(WEIGHT)
            return "leaf"
        if tensor._version == self.version.get(same):
            return None  # as it arrived, or as it was last sent
        self.version[same] = tensor._version
        # A read the block edited in place. From here on the tensor is at a new
        # place in the graph, with a boundary of its own.
        reaches = self.reaches(tensor)
        with torch.enable_grad():
            _, entry = Boundary.apply(tensor, self.anchor, self, ident)
        self.sent[ident] = (entry, True)
        self.moved[same] = ident
        self.version[same] = tensor._version
        return reaches

    def reaches(self, tensor) -> list:
        """The ids a gradient that enters ``tensor``'s graph can arrive at."""
        leaves = {id(leaf): ident for ident, leaf in self.read_leaves()}
        if tensor.grad_fn is None:
            return [leaves[id(tensor)]] if id(tensor) in leaves else []
        found, seen, stack = set(), set(), [tensor.grad_fn]
        while stack:
            node = stack.pop()
            if node is None or node in seen:
                continue
            seen.add(node)
            if isinstance(node, Boundary._backward_cls):
                found.add(self.check(node.ident))
                continue
            variable = getattr(node, "variable", None)  # a leaf's AccumulateGrad
            if variable is not None and id(variable) in leaves:
                found.add(leaves[id(variable)])
            stack.extend(next_node for next_node, _ in node.next_functions)
        return sorted(found)

    def check(self, ident: int) -> int:
        """``ident``, if the host can still take a gradient there."""
        if ident in self.moved:
            raise NotImplementedError(EDITED)
        if ident not in self.link.theirs and ident not in self.sent:
            raise NotImplementedError(STALE)
        return ident

    def position(self, tensor):
        """The id the host knows ``tensor`` by now, or None."""
        ident = self.ids.get(id(tensor))
        if ident is None:
            ident = self.link.held(tensor)
        return self.moved.get(ident, ident)

    def forget(self, ident: int) -> None:
        self.version.pop(ident, None)
        self.moved.pop(ident, None)
        self.leaves.discard(ident)
        self.weights.discard(ident)

    def end_trace(self) -> None:
        self.sent.clear()
        self.ids.clear()

    # -- backward

    def read_leaves(self) -> list:
        """``(id, tensor)`` for each read the block made a leaf that requires grad."""
        return [
            (ident, tensor)
            for ident, (ref, _) in self.link.theirs.items()
            if (tensor := ref()) is not None and tensor.is_leaf and tensor.requires_grad
        ]

    def through(self, roots, grads) -> dict:
        """One backward pass through the runner's graph. Returns the gradient
        that arrived at each boundary and at each read that is a leaf, by id.

        The block's own leaves collect theirs as usual. A read's ``.grad`` is
        set aside for the pass and put back, because what arrives at a read
        goes to the host, which returns the total (`restore`). The graph is
        kept: a `GradRequest` can go through the same nodes again.
        """
        leaves = self.read_leaves()
        totals = [GRAD.__get__(leaf) for _, leaf in leaves]
        for _, leaf in leaves:
            GRAD.__set__(leaf, None)
        self.reached = {}
        try:
            autograd_backward(roots, grads, retain_graph=True)
            for ident, leaf in leaves:
                if GRAD.__get__(leaf) is not None:
                    self.reached[ident] = GRAD.__get__(leaf)
        finally:
            for (_, leaf), total in zip(leaves, totals):
                GRAD.__set__(leaf, total)
        reached, self.reached = self.reached, {}
        return reached

    def answer(self, request: GradRequest) -> None:
        """Take the host's gradient for a tensor this graph sent back through
        the tensor's history, and reply with what arrived at each boundary."""
        if self.sent.get(request.ident) is None:
            raise NotImplementedError(STALE)
        root, entry = self.sent[request.ident]
        if entry:
            self.arriving[request.ident] = request.grad
            reached = self.through([root], None)
        else:
            reached = self.through([root], [request.grad])
        self.link.send(GradReply(reached))

    def restore(self, grads: dict) -> None:
        """Add the gradients the host's leaves collected into the runner's."""
        for ident, leaf in self.read_leaves():
            if ident in grads:
                total = GRAD.__get__(leaf)
                GRAD.__set__(leaf, grads[ident] if total is None else total + grads[ident])


# ---------------------------------------------------------------------- host


class FromRunner(torch.autograd.Function):
    """Where a tensor with a graph in the runner entered the host's graph.
    Attached in place: the tensor is the one the forward goes on with.

    Its inputs are the tensor itself, which stands for its earlier history, and
    the host's tensors for the other ids the runner's graph reaches. Its
    backward asks the runner for the gradient of each.
    """

    @staticmethod
    def forward(ctx, tensor, anchor, graph, ident, own, others, *inputs):
        ctx.graph, ctx.ident, ctx.own, ctx.others = graph, ident, own, others
        ctx.set_materialize_grads(False)
        ctx.mark_dirty(tensor)
        return tensor

    @staticmethod
    def backward(ctx, grad):
        reply = ctx.graph.link.request(GradRequest(ctx.ident, grad), GradReply)
        own = [reply.grads[ident] for ident in ctx.own if ident in reply.grads]
        return (
            functools.reduce(torch.add, own) if own else None,
            None,  # anchor
            None,  # graph
            None,  # ident
            None,  # own
            None,  # others
            *[reply.grads.get(ident) for ident in ctx.others],
        )


class HostGraph:
    """The host's half: the tensors the runner has linked to its graph."""

    def __init__(self, link) -> None:
        self.link = link
        link.graph = self
        # An input that requires grad, so a `FromRunner` stays in the graph when
        # nothing its tensor was built from does. That is the usual case: the
        # server loads the model's weights frozen.
        self.anchor = torch.zeros((), requires_grad=True)
        #: id -> tensor, for this trace: tensors a `FromRunner` is attached to,
        #: and tensors that require grad and went to the runner by value.
        self.entry: dict = {}
        #: ``(interleaver, hooks, hooked ids)`` while a backward block runs.
        self.watching = None

    def outgoing(self, tensor, ident, same):
        if ident in self.link.clones:
            return "weight"
        if tensor.requires_grad and ident not in self.link.mine:
            self.entry[ident] = tensor
        return tensor.requires_grad

    def incoming(self, tensor, ident, grad, same):
        if grad is None:
            return tensor
        if grad == "leaf":
            return tensor.requires_grad_(True)
        reached = [(reach, self.lookup(reach)) for reach in grad]
        own = [reach for reach, other in reached if other is tensor]
        others = [(reach, other) for reach, other in reached if other is not tensor]
        with torch.enable_grad():
            FromRunner.apply(
                tensor,
                self.anchor,
                self,
                ident,
                own,
                [reach for reach, _ in others],
                *[other for _, other in others],
            )
        self.entry[ident] = tensor
        return tensor

    def changed(self) -> tuple:
        return ()

    def forget(self, ident: int) -> None:
        pass

    def lookup(self, ident: int):
        """The host's tensor for ``ident``. ``KeyError`` when the trace it was
        linked in has ended."""
        tensor = self.entry.get(ident)
        return self.link.mine[ident] if tensor is None else tensor

    def take(self) -> dict:
        """The gradients this backward left on the host's leaves, by id, taken
        off them. The totals are kept in the runner (`RunnerGraph.restore`)."""
        grads = {}
        for ident, tensor in self.link.mine.items():
            if tensor.is_leaf and tensor.grad is not None:
                grads[ident] = tensor.grad
                tensor.grad = None
        return grads

    def watch(self, ident: int) -> None:
        """Hand the gradient that arrives at ``ident``'s tensor to the backward
        block, which is parked on ``grad.{ident}``.

        A batched read is a view of the batch that the loss's graph does not go
        through, so the hook goes on the tensor the view is of, and the block
        gets the view's own elements of that gradient. (This is what nnsight's
        ``backward._grad_property`` does in process.)
        """
        interleaver, hooks, hooked = self.watching
        if ident in hooked:
            return
        hooked.add(ident)
        tensor = self.lookup(ident)
        location = f"grad.{ident}"
        batched = getattr(tensor, "_nnsight_batch", False) and tensor._base is not None
        geometry = (tensor.shape, tensor.stride(), tensor.storage_offset())

        def hook(grad):
            try:
                if not batched:
                    return interleaver.handle(location, grad)
                part = grad.as_strided(*geometry)
                served = interleaver.handle(location, part)
                if served is part:
                    return grad
                grad = grad.clone()
                grad.as_strided(*geometry).copy_(served)
                return grad
            finally:
                handle.remove()

        handle = (tensor._base if batched else tensor).register_hook(hook)
        hooks.append(handle)

    def end_trace(self) -> None:
        self.entry.clear()
