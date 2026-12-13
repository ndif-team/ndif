"""The socket between a host and a runner.

`Link` is one end of it. A message crosses as one pickle behind its length, and
the receiver takes messages by type: the caller names the ones it is waiting
for (``messages.py`` is the catalog).

A tensor in a message does not cross as bytes. The pickler finds every tensor,
however deeply it is nested, and sends in its place where the tensor's memory
is, so the other process builds a tensor over the same memory (``share.py``). A
read is not a copy: an in-place edit in either process is an edit in both, at
that moment.

Each tensor that crosses gets an id, and each end of a link keeps a table:

* ``mine``: tensors of this process whose memory the other end has open. This
  end keeps each one, and so its memory, until the other end says it has
  dropped it.
* ``theirs``: tensors this end built over the other end's memory. When the last
  tensor over one of those pieces of memory goes, its id is queued, and the
  queue rides on this end's next message.

A tensor that came from the other end goes back as its id, and arrives there as
the original object. A tensor that is not on a GPU, or cannot be shared for
another reason, crosses by value: the other end gets a copy, and an edit of the
copy stays in the process that made it.

The table belongs to the link and not to the process, so a process with two
links has two tables.
"""

from __future__ import annotations

import collections
import functools
import io
import itertools
import pickle
import socket
import struct
import threading
import weakref

import torch

from . import share

# -- frames --------------------------------------------------------------------

# A message can be hundreds of MB (the values a block saved), so neither side
# copies it more than it has to: the length goes in its own `sendall`, and the
# receiver reads straight into one buffer of the right size.


def send_frame(sock, data) -> None:
    sock.sendall(struct.pack(">Q", len(data)))
    sock.sendall(data)


def recv_frame(sock) -> bytearray:
    size = struct.unpack(">Q", recvn(sock, 8))[0]
    return recvn(sock, size)


def recvn(sock, n: int) -> bytearray:
    buffer = bytearray(n)
    view = memoryview(buffer)
    received = 0
    while received < n:
        count = sock.recv_into(view[received:])
        if not count:
            raise ConnectionError("connection closed before message complete")
        received += count
    return buffer


# -- the link ------------------------------------------------------------------


class ProtocolError(Exception):
    """A message arrived that the receiver was not waiting for.

    The two ends have fallen out of step, and every later message would be read
    as something it is not.
    """


class Copy:
    """A tensor that crosses by value. It unpickles as the tensor itself."""

    def __init__(self, tensor) -> None:
        self.tensor = tensor

    def __reduce__(self):
        return torch.Tensor.__reduce_ex__(self.tensor, pickle.HIGHEST_PROTOCOL)


class Pickler(pickle.Pickler):
    """Sends each tensor as its place in the link's table (`Link.describe`)."""

    def __init__(self, file, link) -> None:
        super().__init__(file, protocol=pickle.HIGHEST_PROTOCOL)
        self.link = link
        # A tensor that appears twice in a message is described once, so it is
        # one object when it arrives. The tensor is kept beside its description
        # so that its `id` stays its own while the message is written.
        self.described: dict = {}

    def persistent_id(self, obj):
        if type(obj) not in (torch.Tensor, torch.nn.Parameter):
            return None
        if id(obj) not in self.described:
            self.described[id(obj)] = (obj, self.link.describe(obj))
        return self.described[id(obj)][1]


class Unpickler(pickle.Unpickler):
    """Builds each tensor from its place in the table (`Link.rebuild`)."""

    def __init__(self, file, link) -> None:
        super().__init__(file)
        self.link = link
        self.rebuilt: dict = {}

    def persistent_load(self, place):
        ident = place[0]
        if ident not in self.rebuilt:
            self.rebuilt[ident] = self.link.rebuild(*place)
        return self.rebuilt[ident]


class Link:
    """One end of the socket between a host and a runner.

    Args:
        sock: the connected socket.
        first: the first id this end gives a tensor. The two ends count in twos
            from different starts, the host from 0 and the runner from 1, so an
            id says which end made it.
        always: ``{type: handler}`` for messages that answer nothing and can
            arrive at any point. Each is handed to its handler wherever this end
            happens to be waiting.
    """

    def __init__(self, sock, first: int, always=None) -> None:
        self.sock = sock
        self.always = always if always is not None else {}
        #: Held for a whole message, so that two threads cannot interleave their
        #: frames or their ids. A thread the block started can print while the
        #: block itself parks.
        self.sending = threading.Lock()
        self.idents = itertools.count(first, 2)
        #: id -> a tensor of this process whose memory the other end has open.
        self.mine: dict = {}
        #: id -> (weak reference to the tensor built here, address of its storage).
        self.theirs: dict = {}
        #: address of a storage over the other end's memory -> the ids built on it.
        self.at: dict = {}
        #: ids of `theirs` whose memory this process has let go of. Appended to
        #: by a finalizer, which can run at any point, so nothing else is done
        #: there: `send` empties it.
        self.dropped: collections.deque = collections.deque()
        #: The GPUs this end shares memory on, synchronized before each message.
        self.cards: set = set()
        #: Addresses of storages that are never shared: a tensor over one is
        #: sent as a clone. The host puts the model's weights here.
        self.kept: frozenset = frozenset()
        #: The ids of the clones made for `kept`.
        self.clones: set = set()
        #: Where a tensor that arrives by value on the CPU is moved to. The
        #: host names the model's device; the runner leaves it where it is.
        self.home = None
        #: This end's half of the gradient graph (``autograd.py``), or None.
        self.graph = None
        #: The runner's interleaver for this request (``worker.py``), or None.
        self.interleaver = None

    @classmethod
    def connect(cls, path: str, first: int, timeout: float = 60.0) -> "Link":
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(path)
        sock.settimeout(None)
        return cls(sock, first)

    # -- messages

    def send(self, message) -> None:
        with self.sending:
            # What this process has queued on a shared tensor has to be done
            # before the other one acts on this message.
            for card in self.cards:
                torch.cuda.synchronize(card)
            released = []
            while self.dropped:
                released.append(self.dropped.popleft())
            for ident in released:
                self.forget(ident)
            changed = self.graph.changed() if self.graph is not None else ()
            buffer = io.BytesIO()
            Pickler(buffer, self).dump((released, changed, message))
            send_frame(self.sock, buffer.getbuffer())

    def receive(self, *expect):
        """The next message that is one of ``expect``.

        Raises:
            ProtocolError: a message arrived that is neither expected nor one of
                ``always``.
        """
        while True:
            frame = io.BytesIO(recv_frame(self.sock))
            # `changed` is read for what rebuilding its tensors does.
            released, changed, message = Unpickler(frame, self).load()
            for ident in released:
                self.mine.pop(ident, None)
            if type(message) in self.always:
                self.always[type(message)](message)
            elif isinstance(message, expect):
                return message
            else:
                wanted = " or ".join(kind.__name__ for kind in expect)
                raise ProtocolError(
                    f"got {type(message).__name__} while waiting for {wanted}"
                )

    def request(self, message, *expect):
        """Send ``message`` and return the reply, one of ``expect``."""
        self.send(message)
        return self.receive(*expect)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass
        self.mine.clear()
        if self.graph is not None:
            # A call between traces links tensors that no trace's end drops.
            self.graph.end_trace()

    # -- tensors

    def held(self, tensor):
        """The id ``tensor`` arrived under, or None if it is not one of `theirs`."""
        if not tensor.is_cuda or tensor.layout is not torch.strided:
            return None
        for ident in self.at.get(tensor.untyped_storage().data_ptr(), ()):
            if self.theirs[ident][0]() is tensor:
                return ident
        return None

    def forget(self, ident: int) -> None:
        _, address = self.theirs.pop(ident)
        self.at[address].remove(ident)
        if not self.at[address]:
            del self.at[address]
        if self.graph is not None:
            self.graph.forget(ident)

    def describe(self, tensor) -> tuple:
        """What crosses in place of ``tensor``: ``(id, layout, memory, grad)``.

        ``memory`` says where the values are: ``("mine", card, handle, offset,
        size)`` for memory of this process, ``("yours", id, same)`` for memory
        of the other end's, where ``same`` says the tensor is the very one that
        arrived under ``id``, or ``("copy", tensor)``. ``grad`` is whatever this
        end's `graph` has to say about the tensor.
        """
        ident = next(self.idents)
        same = layout = None
        if not (tensor.is_cuda and tensor.layout is torch.strided and tensor.numel()):
            memory = ("copy", Copy(tensor.detach()))
        else:
            storage = tensor.untyped_storage()
            idents = self.at.get(storage.data_ptr())
            if idents:
                same = self.held(tensor)
                memory = ("yours", idents[0] if same is None else same, same is not None)
            else:
                if storage.data_ptr() in self.kept:
                    tensor = tensor.detach().clone()
                    self.clones.add(ident)
                card, *where = share.export(tensor.untyped_storage())
                memory = ("mine", card, *where)
                self.cards.add(card)
                self.mine[ident] = tensor
            layout = (
                tensor.dtype,
                tuple(tensor.shape),
                tuple(tensor.stride()),
                tensor.storage_offset(),
            )
        grad = None if self.graph is None else self.graph.outgoing(tensor, ident, same)
        return ident, layout, memory, grad

    def rebuild(self, ident, layout, memory, grad):
        """The tensor `describe` described, in this process."""
        same = None
        if memory[0] == "copy":
            tensor = memory[1]
            if self.home is not None and not tensor.is_cuda:
                tensor = tensor.to(self.home)
        elif memory[0] == "yours":
            tensor = self.mine[memory[1]]
            if memory[2]:
                same = memory[1]
            else:
                tensor = over(tensor.untyped_storage(), layout)
        else:
            _, card, handle, offset, size = memory
            storage = share.Opened.storage(
                card, handle, offset, size, functools.partial(self.dropped.append, ident)
            )
            tensor = over(storage, layout)
            self.cards.add(card)
            self.theirs[ident] = (weakref.ref(tensor), storage.data_ptr())
            self.at.setdefault(storage.data_ptr(), []).append(ident)
        if self.graph is not None:
            tensor = self.graph.incoming(tensor, ident, grad, same)
        return tensor


def over(storage, layout):
    """A tensor of ``layout`` over ``storage``."""
    dtype, shape, stride, offset = layout
    return torch.empty(0, dtype=dtype, device=storage.device).set_(
        storage, offset, shape, stride
    )
