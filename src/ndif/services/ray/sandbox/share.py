"""Sharing a GPU tensor's memory with the process at the other end of a socket.

`export` says where a tensor's memory is, in a form another process can open.
`Opened.storage` builds a storage over that memory in the process that opens
it. Nothing is copied: both processes then read and write the same bytes.

CUDA shares a whole allocation, never part of one, so what crosses is a handle
to the allocation the memory sits in and the memory's offset inside it. PyTorch
takes its allocations from the driver in large blocks and puts many tensors in
each, so the process that opens one can reach everything else in that block.

This calls the CUDA driver directly, not ``torch.multiprocessing``. PyTorch's
own sharing counts references across processes in a file both must update,
which a killed process never does, and the sender then keeps the memory for as
long as it lives. Here nothing is counted: whoever owns the memory keeps the
tensor until the other process says it is done (``wire.Link``).

It does not work with ``PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True``,
whose memory is not allocated in a way the driver can share by handle.
"""

from __future__ import annotations

import ctypes
import threading
import weakref

import torch


class Handle(ctypes.Structure):
    """The driver's ``CUipcMemHandle``: 64 bytes that name one allocation."""

    _fields_ = [("bytes", ctypes.c_ubyte * 64)]


#: ``CU_IPC_MEM_LAZY_ENABLE_PEER_ACCESS``, the one flag the driver accepts.
LAZY_PEER_ACCESS = 1

_driver = None


def driver():
    """The CUDA driver library, which torch has already loaded."""
    global _driver
    if _driver is None:
        library = ctypes.CDLL("libcuda.so.1")
        address, size = ctypes.c_uint64, ctypes.c_size_t
        library.cuMemGetAddressRange_v2.argtypes = [
            ctypes.POINTER(address),
            ctypes.POINTER(size),
            address,
        ]
        library.cuIpcGetMemHandle.argtypes = [ctypes.POINTER(Handle), address]
        library.cuIpcOpenMemHandle_v2.argtypes = [
            ctypes.POINTER(address),
            Handle,
            ctypes.c_uint,
        ]
        library.cuIpcCloseMemHandle.argtypes = [address]
        _driver = library
    return _driver


def check(code: int, call: str) -> None:
    if code:
        raise RuntimeError(f"CUDA driver error {code} from {call}")


def export(storage) -> tuple:
    """Where ``storage`` is: ``(card, handle, offset, size)``.

    ``handle`` names the allocation the storage sits in, ``offset`` is where the
    storage starts inside it, and ``size`` is the storage's length, in bytes.

    The card is synchronized first, so the kernels this process has queued on
    the memory have finished before another process reads it.
    """
    card = storage.device.index
    pointer = storage.data_ptr()
    base, length, handle = ctypes.c_uint64(), ctypes.c_size_t(), Handle()
    # The driver's calls act on the calling thread's current context, which a
    # synchronize inside this block makes the card's.
    with torch.cuda.device(card):
        torch.cuda.synchronize()
        check(
            driver().cuMemGetAddressRange_v2(
                ctypes.byref(base), ctypes.byref(length), pointer
            ),
            "cuMemGetAddressRange",
        )
        if driver().cuIpcGetMemHandle(ctypes.byref(handle), base):
            raise RuntimeError(
                "This GPU memory cannot be shared with another process. That is "
                "what PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True does to "
                "every allocation: unset it for this process."
            )
    return card, bytes(handle), pointer - base.value, storage.nbytes()


class Opened:
    """One allocation of another process, opened in this one.

    Closed when the last storage built over it is dropped.
    """

    #: Every allocation this process has open, by ``(card, handle)``. The driver
    #: refuses to open one twice.
    all: "weakref.WeakValueDictionary" = weakref.WeakValueDictionary()
    lock = threading.Lock()

    def __init__(self, card: int, handle: bytes) -> None:
        self.card = card
        pointer = ctypes.c_uint64()
        with torch.cuda.device(card):
            torch.cuda.synchronize()
            check(
                driver().cuIpcOpenMemHandle_v2(
                    ctypes.byref(pointer),
                    Handle.from_buffer_copy(handle),
                    LAZY_PEER_ACCESS,
                ),
                "cuIpcOpenMemHandle",
            )
        self.pointer = pointer.value

    def __del__(self) -> None:
        pointer = getattr(self, "pointer", None)
        if pointer is not None:
            with torch.cuda.device(self.card):
                driver().cuIpcCloseMemHandle(pointer)

    @classmethod
    def storage(cls, card: int, handle: bytes, offset: int, size: int, dropped=None):
        """A storage over ``size`` bytes at ``offset`` in the allocation
        ``handle`` names.

        ``dropped`` is called with no arguments when the storage is freed, which
        is when the last tensor over it goes. It can be called at any point, from
        any thread, so it must do no more than append to a list.
        """
        with cls.lock:
            opened = cls.all.get((card, handle))
            if opened is None:
                opened = cls.all[(card, handle)] = cls(card, handle)
        piece = Piece(opened, offset, size)
        if dropped is not None:
            weakref.finalize(piece, dropped)
        # torch keeps `piece` for as long as the storage lives, and nothing else
        # does, so the two are dropped together.
        return torch.as_tensor(piece, device=f"cuda:{card}").untyped_storage()


class Piece:
    """Part of an `Opened` allocation, described the way torch reads GPU memory
    it did not allocate (``__cuda_array_interface__``)."""

    def __init__(self, opened: Opened, offset: int, size: int) -> None:
        self.opened = opened
        self.__cuda_array_interface__ = {
            "shape": (size,),
            "typestr": "|u1",
            "data": (opened.pointer + offset, False),
            "version": 2,
        }
