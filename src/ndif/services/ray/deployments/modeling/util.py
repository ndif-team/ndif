"""Modeling utilities."""

import asyncio
import contextvars
import logging
import os
import re
import threading
from typing import TYPE_CHECKING, Any, Callable, Dict, Tuple

import torch

if TYPE_CHECKING:
    from .....common.schema.request import BackendRequestModel

logger = logging.getLogger("ndif.modeling")


class LogStream:
    """A stdout stand-in that streams the user's prints back as LOG responses."""

    def __init__(self, request: "BackendRequestModel") -> None:
        from nnsight.schema.response import Status

        self._request = request
        self._status = Status.LOG
        self._buffer = ""

    def write(self, text: str) -> int:
        self._buffer += text
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._request.respond(self._status, line)
        return len(text)

    def flush(self) -> None:
        if self._buffer:
            self._request.respond(self._status, self._buffer)
            self._buffer = ""


def _downloaded(repo_dir: str) -> bool:
    """Whether a HF cache repo has real weights (not just a stub .config)."""
    snapshots = os.path.join(repo_dir, "snapshots")
    try:
        return any(
            not name.endswith(".config")
            for revision in os.listdir(snapshots)
            for name in os.listdir(os.path.join(snapshots, revision))
        )
    except OSError:
        return False


def get_downloaded_models() -> list[str]:
    """Repo ids of models present in the local HuggingFace cache.

    Reads directory names only. ``Controller.status`` calls this on the
    controller's event loop, and ``scan_cache_dir`` stats every file of every
    revision: on a shared filesystem that takes tens of seconds, during which
    deploys, node syncs and every other status call wait.
    """
    try:
        from huggingface_hub.constants import HF_HUB_CACHE

        entries = list(os.scandir(HF_HUB_CACHE))
    except Exception:
        logger.debug("Could not read the HuggingFace cache", exc_info=True)
        return []
    # The cache names a model repo "models--{org}--{name}".
    return [
        entry.name[len("models--") :].replace("--", "/")
        for entry in entries
        if entry.name.startswith("models--") and _downloaded(entry.path)
    ]


def kill_thread(ident: "int | None") -> None:
    """Inject ``SystemExit`` into the thread ``ident`` (best-effort interruption).

    Uses CPython's async-exception API, which only fires at a bytecode boundary
    in the target thread — it cannot interrupt a native call (a CUDA kernel, a
    large tensor op) already in flight.
    """
    import ctypes

    if ident is None or ident not in {t.ident for t in threading.enumerate()}:
        return

    res = ctypes.pythonapi.PyThreadState_SetAsyncExc(
        ctypes.c_long(ident), ctypes.py_object(SystemExit)
    )
    if res > 1:
        # Somehow targeted more than one thread; undo to avoid collateral damage.
        ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_long(ident), None)


def run_on_own_thread(fn: Callable[[], Any], name: str) -> "asyncio.Future":
    """Run ``fn`` on a new thread of its own; the returned future gets its result.

    Use it for any work ``kill_thread`` may target. Cancelling the future
    abandons the thread; it does not stop it.

    An injected exception can land after ``fn`` has returned (a sandboxed
    interrupt unblocks the host thread before injecting). On a pooled thread
    (``asyncio.to_thread``) it would fire in the next request's work item,
    outside its ``try``, killing the thread and leaving that request's future
    unresolved, which wedges the replica. On a thread of its own it lands
    inside ``fn`` or, once the thread has exited, nowhere.
    """
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def resolve(result: Any, error: "BaseException | None") -> None:
        if future.cancelled():
            return
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)

    def body() -> None:
        try:
            result, error = fn(), None
        except BaseException as exception:
            result, error = None, exception
        loop.call_soon_threadsafe(resolve, result, error)

    threading.Thread(
        target=contextvars.copy_context().run, args=(body,), name=name, daemon=True
    ).start()
    return future


def set_default_gpu(gpu_mem_bytes_by_id: Dict[int, int]) -> None:
    """Pin the process's default CUDA device to the first assigned GPU.

    Must run before any other CUDA call: the CUDA context is created
    on the current device, so without this it lands on cuda:0 rather than on a
    GPU this replica was actually assigned.
    """
    if not gpu_mem_bytes_by_id:
        return

    torch.cuda.set_device(next(iter(gpu_mem_bytes_by_id)))


def redispatch(module, device_map: Dict[str, Any]) -> None:
    """Move an already-dispatched module onto ``device_map``, keeping nnsight's
    forwards.

    nnsight's controller lives in each module's instance ``forward``, the slot
    accelerate's wrapper also uses (``run_body`` calls the ``_hf_hook`` itself).
    Both steps of a re-dispatch overwrite it: ``remove_hook_from_module`` writes
    ``_old_forward`` back, and ``dispatch_model`` wraps that. Left like that, the
    model runs uninstrumented and every trace raises ``OutOfOrderError``.
    So the slots are saved first and written back after the new hooks are on;
    restoring before ``dispatch_model`` would have accelerate wrap the controller
    and run its hook twice. By value rather than by nnsight type, so it holds for
    whatever nnsight puts in the slot. The old hooks still have to come off, or
    ``dispatch_model`` stacks a second set on them. ``skip_keys`` is what
    transformers passes on the initial load: a kwarg the hook must not move.
    """
    from accelerate import dispatch_model
    from accelerate.hooks import remove_hook_from_module

    forwards = {
        submodule: submodule.__dict__["forward"]
        for submodule in module.modules()
        if "forward" in submodule.__dict__
    }
    for submodule in module.modules():
        if getattr(submodule, "_hf_hook", None) is not None:
            remove_hook_from_module(submodule)

    dispatch_model(
        module,
        device_map=device_map,
        skip_keys=getattr(module, "_skip_keys_device_placement", None),
    )

    for submodule, forward in forwards.items():
        submodule.__dict__["forward"] = forward


def set_process_limits(gpu_mem_bytes_by_id: Dict[int, int]) -> None:
    """Cap this process' CUDA allocations per GPU to its assigned byte budget.

    The fraction is clamped to ``[0, 1]`` since a budget may exceed the card's
    physical memory.
    """
    for gpu_id, mem_bytes in gpu_mem_bytes_by_id.items():
        total = torch.cuda.get_device_properties(gpu_id).total_memory
        fraction = min(1.0, max(0.0, mem_bytes / total))
        torch.cuda.set_per_process_memory_fraction(fraction, gpu_id)
        logger.info(
            f"GPU {gpu_id}: limited to {mem_bytes} bytes "
            f"({fraction:.3f} of {total} total)"
        )


def build_max_memory(gpu_mem_bytes_by_id: Dict[int, int]) -> Dict[int, int]:
    """Build accelerate's ``max_memory`` map for the assigned GPUs."""
    max_memory: Dict[int, int] = {}
    for gpu_id, mem_bytes in gpu_mem_bytes_by_id.items():
        total = torch.cuda.get_device_properties(gpu_id).total_memory
        max_memory[gpu_id] = min(mem_bytes, total)
    return max_memory


def verify_device_placement(model: Any, gpu_ids: Any) -> None:
    """Assert every model tensor sits on the requested GPUs and nowhere else."""
    expected = {int(gpu_id) for gpu_id in gpu_ids}

    module = model._module

    seen: set[int] = set()
    for name, tensor in [
        *module.named_parameters(),
        *module.named_buffers(),
    ]:
        device = tensor.device

        if device.type == "meta":
            raise RuntimeError(
                f"'{name}' is still on the meta device (weights not dispatched)"
            )
        if device.type != "cuda":
            raise RuntimeError(
                f"'{name}' is on '{device}', expected one of CUDA devices {sorted(expected)}"
            )
        if device.index not in expected:
            raise RuntimeError(
                f"'{name}' is on cuda:{device.index}, "
                f"outside the assigned set {sorted(expected)}"
            )

        seen.add(device.index)

    missing = expected - seen
    if missing:
        raise RuntimeError(
            f"No tensors were placed on assigned GPUs {sorted(missing)}"
        )


def gpu_baselines(gpu_mem_bytes_by_id: Dict[int, int]) -> Dict[int, int]:
    """Reset each assigned GPU's peak-allocation counter and snapshot the current
    allocation, so a request's own footprint can be read afterward.
    """
    baselines: Dict[int, int] = {}
    for gpu_id in gpu_mem_bytes_by_id:
        try:
            torch.cuda.reset_peak_memory_stats(gpu_id)
            baselines[gpu_id] = torch.cuda.memory_allocated(gpu_id)
        except Exception:
            continue
    return baselines


def gpu_peaks(baselines: Dict[int, int]) -> Dict[int, Tuple[int, int]]:
    """Read each device's peak allocation since ``gpu_baselines``.

    Returns ``{gpu_id: (baseline_bytes, peak_bytes)}``.
    """
    per_device: Dict[int, Tuple[int, int]] = {}
    for gpu_id, baseline in baselines.items():
        try:
            per_device[gpu_id] = (baseline, torch.cuda.max_memory_allocated(gpu_id))
        except Exception:
            continue
    return per_device


def is_oom(exception: BaseException) -> bool:
    """Whether this failure was the CUDA allocator refusing an allocation.

    ``torch.cuda.OutOfMemoryError`` by type; the message
    is the fallback, since a block can wrap or re-raise its own way out of a
    nested call and still be the same failure.
    """
    if isinstance(exception, torch.cuda.OutOfMemoryError):
        return True
    return "CUDA out of memory" in str(exception)


# The allocator says how much it could not give you, and on which card.
_REFUSED = re.compile(r"Tried to allocate ([\d.]+)\s*([KMGT]?i?B)", re.IGNORECASE)
_ON_DEVICE = re.compile(r"GPU (\d+)")
_UNITS = {"B": 1, "KIB": 1024, "MIB": 1024**2, "GIB": 1024**3, "TIB": 1024**4}


def _refused_allocation(message: str) -> "Tuple[int | None, int] | None":
    """``(device, bytes)`` of the allocation the allocator turned down."""
    refused = _REFUSED.search(message)
    if refused is None:
        return None

    scale = _UNITS.get(refused.group(2).upper())
    if scale is None:
        return None

    on_device = _ON_DEVICE.search(message)
    return (
        int(on_device.group(1)) if on_device else None,
        int(float(refused.group(1)) * scale),
    )


def alloc_shortfall(
    exception: BaseException, gpu_mem_bytes_by_id: Dict[int, int]
) -> "Dict[str, int] | None":
    """Of the allocation the allocator refused, the part that would not fit.

    It answers "how much do I have to free", which the refused allocation's own
    size does not. Reserved rather than allocated, because the cap is enforced
    against what the allocator has reserved from the driver, not against what
    tensors hold.

    Taken from the message rather than from torch's OOM observer: the observer is
    out-of-band state that fires on refusals torch then recovers from, so it has to
    be cleared per request and can still hand a later failure someone else's
    number.

    Approximate: the allocator frees cached blocks and retries before finally
    failing, so the reserved figure is a moving snapshot, and the message rounds.
    """
    refusal = _refused_allocation(str(exception))
    if refusal is None:
        return None

    device, requested = refusal
    if device is None:
        # No GPU named. Unambiguous only when this actor holds exactly one.
        if len(gpu_mem_bytes_by_id) != 1:
            return None
        device = next(iter(gpu_mem_bytes_by_id))

    budget = gpu_mem_bytes_by_id.get(device)
    if budget is None:
        return None

    try:
        reserved = torch.cuda.max_memory_reserved(device)
    except Exception:
        return None

    return {str(device): max(requested - (budget - reserved), 0)}


def request_meta(
    per_device: Dict[int, Tuple[int, int]],
    gpu_mem_bytes_by_id: Dict[int, int],
    exec_ms: "float | None",
    exception: "BaseException | None" = None,
) -> Dict[str, Any]:
    """What the just-finished request cost, for the response that ends its job."""
    by_gpu: Dict[str, int] = {}
    pct_by_gpu: Dict[str, float] = {}
    for gpu_id, (baseline, peak) in per_device.items():
        used = max(peak - baseline, 0)
        by_gpu[str(gpu_id)] = used
        headroom = gpu_mem_bytes_by_id.get(gpu_id, 0) - baseline
        pct_by_gpu[str(gpu_id)] = (
            round(used / headroom * 100, 2) if headroom > 0 else 0.0
        )

    meta: Dict[str, Any] = {
        "runtime": round(exec_ms / 1000, 4) if exec_ms is not None else None,
        "max_memory_usage": max(by_gpu.values()) if by_gpu else 0,
        "max_mem_by_gpu": by_gpu,
        "max_mem_pct_by_gpu": pct_by_gpu,
    }

    if exception is not None and is_oom(exception):
        meta["alloc_shortfall_by_gpu"] = alloc_shortfall(
            exception, gpu_mem_bytes_by_id
        )

    return meta


def resolve_dtype(dtype: str) -> Any:
    """Resolve a dtype name (e.g. ``"bfloat16"``) to a concrete ``torch.dtype``.

    A quantization name (``"nf4"``, ``"int8"``, ...) resolves to what that format
    computes in, not to its storage width.
    """
    from nnsight.modeling.quantization import quantization

    # nnsight owns the table, so a format added there is understood here.
    quantized = quantization(dtype)
    if quantized is not None:
        return resolve_dtype(quantized.compute_dtype)
    # Accepts its own inverse: `str(torch.bfloat16)` is "torch.bfloat16".
    resolved = getattr(torch, str(dtype).removeprefix("torch."), None)
    if not isinstance(resolved, torch.dtype):
        raise ValueError(f"Unknown torch dtype: {dtype!r}")
    return resolved


_CPU_PICKLE_MODULE = None


def cpu_pickle_module():
    """A ``pickle``-module stand-in for ``torch.save(..., pickle_module=...)``
    on the result path, overriding plain pickle where plain pickle would either
    bloat the blob or refuse the user's own types.

    User-defined classes survive the trip back. Two overrides, chosen by where
    the class came from:

    - Arrived by value from the client (it is in cloudpickle's dynamic-class
      tracker, populated when the request deserialized — all three execution
      paths serialize results in the process that deserialized the request, so
      the tracker is authoritative) → an unverified by-reference pointer,
      ``getattr(import_module(mod), name, <by-value twin>)``. The client
      provably had the class — it sent it — so resolving the pointer there
      yields the original class and ``isinstance`` against the user's own import
      holds. The ``getattr`` default is a cloudpickle by-value copy of the
      class, so a load somewhere the name doesn't resolve still yields a working
      twin rather than an error.
    - Born inside the traced block → cloudpickle by value. Dynamic functions
      get the same fallback. Anything importable on both sides keeps plain
      pickle's by-reference handling.

    The stream stays loadable by a stock client: it references only stdlib,
    torch, and cloudpickle symbols.

    The pickler keys off process-global state only (cloudpickle's tracker), so
    the one module object is safe to share across requests and call sites.
    """
    global _CPU_PICKLE_MODULE
    if _CPU_PICKLE_MODULE is not None:
        return _CPU_PICKLE_MODULE

    import importlib
    import pickle
    import types

    import cloudpickle

    try:
        # Private, hence the guard: if a cloudpickle release moves it, by-value
        # arrivals fall through to the by-value fallback below — results still
        # serialize, only class identity on the client degrades to a twin.
        from cloudpickle.cloudpickle import (
            _DYNAMIC_CLASS_TRACKER_BY_CLASS as _arrived_by_value,
        )
    except ImportError:  # pragma: no cover - depends on cloudpickle internals
        _arrived_by_value = {}

    class _ByValue:
        """A cloudpickle blob of one object, reduced to ``pickle.loads(blob)``.

        The ``getattr`` default in the class pointer has to be an object in the
        stream whose reconstruction is the by-value twin; handing ``getattr``
        the class itself would just recurse into the pointer reducer.
        """

        __slots__ = ("blob",)

        def __init__(self, obj: Any) -> None:
            self.blob = cloudpickle.dumps(obj)

    def resolves_here(obj: Any) -> bool:
        """Would plain pickle's verified by-reference save succeed for ``obj``?

        The same import-and-compare pickle itself performs, but asked before
        the save: pickle raises ``PicklingError`` from inside ``dump`` with no
        way to catch it per-object, so the only place to choose a fallback is
        ahead of time.
        """
        try:
            target = importlib.import_module(obj.__module__)
            for part in obj.__qualname__.split("."):
                target = getattr(target, part)
            return target is obj
        except Exception:
            return False

    def by_value(obj: Any) -> tuple:
        return (pickle.loads, (cloudpickle.dumps(obj),))

    class TensorStoragePickler(pickle.Pickler):
        def _carrier(self, name: str):
            # A bare module object per module name, shared across the dump so
            # pickle's memo collapses repeated pointers into one import. Bare
            # rather than sys.modules[name]: only the name must cross, and a
            # synthesized carrier can't drag anything else into the stream.
            carriers = self.__dict__.setdefault("_module_carriers", {})
            if name not in carriers:
                carriers[name] = types.ModuleType(name)
            return carriers[name]

        def reducer_override(self, obj):
            if torch.is_tensor(obj) and obj.device.type != "cpu":
                return obj.detach().to("cpu").__reduce_ex__(pickle.HIGHEST_PROTOCOL)
            if isinstance(obj, types.ModuleType):
                return (importlib.import_module, (obj.__name__,))
            if isinstance(obj, _ByValue):
                return (pickle.loads, (obj.blob,))
            if isinstance(obj, type):
                if obj in _arrived_by_value:
                    name = getattr(obj, "__qualname__", None)
                    module = getattr(obj, "__module__", None)
                    # isidentifier() rejects dotted qualnames and `<locals>`;
                    # neither can be resolved by one getattr, so they go by value.
                    if (
                        isinstance(module, str)
                        and module
                        and isinstance(name, str)
                        and name.isidentifier()
                    ):
                        return (getattr, (self._carrier(module), name, _ByValue(obj)))
                    return by_value(obj)
                if resolves_here(obj):
                    return NotImplemented
                return by_value(obj)
            if isinstance(obj, types.FunctionType) and not resolves_here(obj):
                return by_value(obj)
            return NotImplemented

    module = types.ModuleType("cpu_pickle_module")
    for key, value in pickle.__dict__.items():
        setattr(module, key, value)
    module.Pickler = TensorStoragePickler

    _CPU_PICKLE_MODULE = module
    return _CPU_PICKLE_MODULE
