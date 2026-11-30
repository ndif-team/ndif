"""One end of the host-runner socket, driven by a scripted peer.

`Link` receives by type: the caller names what it is waiting for, messages that
can arrive at any point are handed to their handlers on the way, and anything
else is an error where it arrives. Before it, a message of the wrong kind was
read as whatever the receiver expected, and failed later in an unrelated place
(#362).

It also finds the tensors in a message. The ones here are on the CPU, which
cross by value; the ones that share GPU memory need two processes and a GPU,
and are in ``test_sandbox_shared_memory.py``.

No GPUs, no model, no runner: a socket pair and a thread that plays the peer.
"""

from __future__ import annotations

import socket
import threading

import pytest

torch = pytest.importorskip("torch")

from ndif.services.ray.sandbox.messages import (
    Call,
    Interleave,
    Park,
    Print,
    Reply,
    Resume,
    Source,
)
from ndif.services.ray.sandbox.wire import Link, ProtocolError


def pair(always=None):
    """Two connected links: the host's (ids from 0) and the runner's (from 1)."""
    ours, theirs = socket.socketpair()
    return Link(ours, 0, always), Link(theirs, 1)


def linked(script, always=None):
    """A link whose peer answers each message with the next list in ``script``."""
    link, other = pair(always)

    def play():
        for answers in script:
            other.receive(object)
            for answer in answers:
                other.send(answer)

    thread = threading.Thread(target=play, daemon=True)
    thread.start()
    return link, thread


def test_a_request_returns_the_reply_it_named():
    link, thread = linked([[Park(0, None)]])

    answer = link.request(Resume(0, ("value",), None), Park)

    assert answer == Park(0, None)
    thread.join(timeout=5)


def test_what_can_arrive_at_any_point_is_served_on_the_way():
    printed = []
    link, thread = linked(
        [[Print("one"), Print("two"), Park(0, None)]],
        always={Print: lambda message: printed.append(message.text)},
    )

    answer = link.request(Resume(0, (), None), Park)

    assert printed == ["one", "two"]
    assert isinstance(answer, Park)
    thread.join(timeout=5)


def test_a_message_nobody_was_waiting_for_is_named():
    # The shape of #362: the host waits for a worker's park and the runner, out
    # of step, starts its next run.
    link, thread = linked([[Interleave("_call", [], [], [], {})]])

    with pytest.raises(ProtocolError, match="got Interleave while waiting for Park"):
        link.request(Resume(0, (), None), Park)
    thread.join(timeout=5)


def test_a_control_request_is_told_from_a_park_by_its_type():
    link, thread = linked([[Park(0, Source("model.h.0"))], [Park(0, None)]])

    first = link.request(Resume(0, ("value",), None), Park)
    assert isinstance(first.pending, Source) and first.pending.path == "model.h.0"
    assert link.request(Reply(0, (None,)), Park).pending is None
    thread.join(timeout=5)


def test_frames_sent_from_two_threads_arrive_whole():
    # A frame is a header and a body, sent one after the other, and a thread a
    # block started can print while the block itself parks.
    sender, receiver = pair()
    texts, count = ("a" * 64, "b" * 64), 2000

    def send(text):
        for _ in range(count):
            sender.send(Print(text))

    threads = [threading.Thread(target=send, args=(text,), daemon=True) for text in texts]
    for thread in threads:
        thread.start()
    received = [receiver.receive(Print).text for _ in range(2 * count)]

    assert [received.count(text) for text in texts] == [count, count]


class Box:
    def __init__(self, tensor):
        self.inner = {"deep": [tensor]}


def test_a_tensor_is_found_at_any_depth_and_stays_one_object():
    sender, receiver = pair()
    twice, boxed = torch.arange(6.0).reshape(2, 3), torch.ones(4, dtype=torch.int64)

    sender.send(Call("model.lm_head", False, (twice, [Box(boxed)]), {"again": twice}))
    call = receiver.receive(Call)

    assert torch.equal(call.args[0], twice)
    assert torch.equal(call.args[1][0].inner["deep"][0], boxed)
    # One tensor in the message is one tensor on arrival.
    assert call.kwargs["again"] is call.args[0]


def test_a_tensor_on_the_cpu_crosses_by_value():
    sender, receiver = pair()
    tensor = torch.zeros(3)

    sender.send(Resume(0, (tensor,), None))
    copy = receiver.receive(Resume).args[0]
    copy += 1

    assert torch.equal(tensor, torch.zeros(3))
    # Nothing to keep for the other end, and nothing for it to let go of.
    assert not sender.mine and not receiver.theirs


def test_a_parameter_arrives_as_a_plain_tensor():
    sender, receiver = pair()

    sender.send(Resume(0, (torch.nn.Parameter(torch.ones(2)),), None))
    arrived = receiver.receive(Resume).args[0]

    assert type(arrived) is torch.Tensor and not arrived.requires_grad
