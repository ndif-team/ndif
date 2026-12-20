"""The model actor the controller deploys.

The controller places a model actor per replica and drives its HOT<->WARM
transitions (``to_cache`` / ``from_cache``); the queue's replica dispatches
requests to it (``run``).
"""

import asyncio
import contextlib
import gc
import io
import logging
import threading
import time
import traceback
from typing import Dict, Optional

import ray
import torch
import zstandard
from pydantic import BaseModel
from transformers.integrations.accelerate import _get_device_map

from nnsight.modeling.huggingface import HuggingFaceModel
from nnsight.schema.response import Status
from nnsight.tracing.globals import block_scope
from nnsight.tracing.util import clean_traceback, filter_traceback

from .....common.errors import RequestError
from .....common.metrics import (
    ExecutionTimeMetric,
    GPUMemMetric,
    ModelLoadTimeMetric,
    RequestResponseSizeMetric,
)
from .....common.providers.objectstore import ObjectStoreProvider
from .....common.providers.ray import CachedActorError
from .....common.schema.request import BackendRequestModel
from .....common.telemetry import bind, elapsed_ms, event
from .....common.types import MODEL_KEY, REPLICA_ID
from .nns import (
    DEVICE_FAULTS,
    clear_sources,
    execute_program_block,
    execute_traced_block,
    prepare_program_block,
    prepare_traced_block,
)
from .util import (
    LogStream,
    build_max_memory,
    cpu_pickle_module,
    gpu_baselines,
    gpu_peaks,
    kill_thread,
    redispatch,
    request_meta,
    resolve_dtype,
    run_on_own_thread,
    set_default_gpu,
    set_process_limits,
    verify_device_placement,
)


logger = logging.getLogger("ndif.modeling")

# cancel(reason=...) value meaning "this request was not at fault and is still
# runnable — re-queue it rather than failing it".
KILL_REASON_PREEMPTED = "preempted"


class BaseModelDeploymentArgs(BaseModel):
    """Constructor arguments the controller passes to a model actor."""

    model_key: MODEL_KEY
    replica_id: Optional[REPLICA_ID] = None
    execution_timeout: Optional[float] = None
    gpu_mem_bytes_by_id: Dict[int, int] = {}
    dtype: str = "bfloat16"


class BaseModelDeployment:
    """Base model actor. See module docstring."""

    #: Whether a replica of this actor can be parked HOT->WARM rather than torn
    #: down. Read off the class, before any replica exists, because the decision
    #: is made while choosing what to evict.
    CACHEABLE: bool = True

    def __init__(
        self,
        model_key: MODEL_KEY,
        execution_timeout: Optional[float] = None,
        gpu_mem_bytes_by_id: Optional[Dict[int, int]] = None,
        dtype: str = "bfloat16",
        replica_id: Optional[REPLICA_ID] = None,
    ) -> None:
        # Install the telemetry sinks here: each Ray actor is its own process.
        from .....common.providers.influx import InfluxProvider
        from .....common.providers.loki import LokiProvider

        LokiProvider.connect()
        InfluxProvider.connect()

        self.model_key = model_key
        self.replica_id = replica_id
        self.execution_timeout = execution_timeout
        self.gpu_mem_bytes_by_id = gpu_mem_bytes_by_id or {}
        # Two halves of one setting, because a quantization is not a torch.dtype.
        self.dtype_name = dtype
        self.dtype = resolve_dtype(dtype)
        self.model = None
        self.cached = False
        # Schemas and verified IR hashes for program requests (prepare_program_block).
        self._program_cache: dict = {}

        self.kill_switch = asyncio.Event()
        # Explicit: re-queues go to the front, so a re-queued cancel re-runs forever.
        self.kill_reason: Optional[str] = None
        self.execution_ident: Optional[int] = None

        self.runtime_context = ray.get_runtime_context()

        with bind(model_key=model_key, replica_id=replica_id):
            self.model = self.load_from_disk()
        # The first request's imports, so the freeze below covers them.
        from .....common.providers.redis import RedisProvider  # noqa: F401

        # Move the loaded model's objects out of the collector's reach so the full
        # gc.collect in cleanup() does not scan them on every request. Nothing
        # per-request exists yet, so nothing frozen here is ever garbage. from_cache
        # does not refreeze: a request preempted by to_cache may still have a
        # thread running then.
        gc.collect()
        gc.freeze()

        logger.info(f"ModelActor constructed for {model_key}")

    def load_from_disk(self) -> HuggingFaceModel:
        """Load weights from the local cache and dispatch them onto the GPUs."""
        started_at = time.time()

        set_default_gpu(self.gpu_mem_bytes_by_id)
        set_process_limits(self.gpu_mem_bytes_by_id)

        gpu_ids = sorted(self.gpu_mem_bytes_by_id)
        # transformers.pipeline puts a model whose device map resolves to one card
        # on cuda:0, whatever the map said; only device= is honored.
        if len(gpu_ids) == 1:
            placement = {"device": gpu_ids[0]}
        else:
            placement = {
                "device_map": "balanced",
                "max_memory": build_max_memory(self.gpu_mem_bytes_by_id),
            }

        model = HuggingFaceModel.from_model_key(
            self.model_key,
            dispatch=True,
            # The name, not the resolved dtype: a quantization has to reach
            # nnsight's loader as a name for it to build a quantizer config.
            dtype=self.dtype_name,
            **placement,
        )

        torch.cuda.synchronize()

        model._module.requires_grad_(False)

        verify_device_placement(model, self.gpu_mem_bytes_by_id.keys())

        logger.info(
            f"Loaded {self.model_key} onto GPUs {sorted(self.gpu_mem_bytes_by_id)}"
        )
        ModelLoadTimeMetric.update(
            duration_ms=elapsed_ms(started_at),
            load_type="initial",
            num_gpus=len(self.gpu_mem_bytes_by_id),
        )

        return model

    async def to_cache(self) -> None:
        """Offload weights GPU->CPU (HOT->WARM), freeing the GPU memory."""
        await self.cancel(KILL_REASON_PREEMPTED)

        self.model._module.to("cpu")
        # Keyed by the placement just left; nothing will hit it again.
        self._program_cache.clear()

        torch.cuda.synchronize()
        gc.collect()
        # PyTorch allocates cuBLAS's workspace like a tensor and keeps it, and
        # empty_cache cannot return the block it sits in.
        torch._C._cuda_clearCublasWorkspaces()
        torch.cuda.empty_cache()

        self.cached = True

        # The controller books these cards as free.
        for gpu_id in self.gpu_mem_bytes_by_id:
            allocated = torch.cuda.memory_allocated(gpu_id)
            if allocated > 256 * 2**20:
                raise RuntimeError(
                    f"GPU {gpu_id} still holds {allocated / 2**20:.0f} MiB after "
                    "the weights moved to CPU"
                )

    def from_cache(self, gpu_mem_bytes_by_id: Dict[int, int]) -> None:
        """Restore weights CPU->GPU (WARM->HOT) under the new GPU allocation."""
        self.gpu_mem_bytes_by_id = gpu_mem_bytes_by_id

        started_at = time.time()

        set_default_gpu(self.gpu_mem_bytes_by_id)
        set_process_limits(self.gpu_mem_bytes_by_id)
        max_memory = build_max_memory(self.gpu_mem_bytes_by_id)

        module = self.model._module

        device_map = _get_device_map(module, "balanced", max_memory, None)
        redispatch(module, device_map)
        # pipe() puts its inputs on the pipeline's device.
        self.model.pipeline.device = torch.device("cuda", min(self.gpu_mem_bytes_by_id))

        torch.cuda.synchronize()
        gc.collect()
        torch.cuda.empty_cache()

        verify_device_placement(self.model, self.gpu_mem_bytes_by_id.keys())

        self.cached = False

        with bind(model_key=self.model_key, replica_id=self.replica_id):
            ModelLoadTimeMetric.update(
                duration_ms=elapsed_ms(started_at),
                load_type="from_cache",
                num_gpus=len(self.gpu_mem_bytes_by_id),
            )

    async def run(self, request: "BackendRequestModel") -> None:
        """Execute a request against this actor's live model, on a worker thread
        raced against ``execution_timeout`` and ``cancel()`` (via ``kill_switch``).

        A template: :meth:`execute` is the worker-thread body (deserialize, run the
        block, return its result blob + deserialize_ms), and :meth:`execution_scope`
        / :meth:`interrupt` / :meth:`format_error` / :meth:`error_name` /
        :meth:`cleanup` are the seams a
        subclass overrides to run the block elsewhere (see the sandbox deployment).
        Everything else — the timeout/cancel race, metrics, event logs,
        cleanup/restart, and the RUNNING/COMPLETED/ERROR responses — is shared.
        """
        # block_scope encloses format_error: a traceback reads the block's lines.
        with bind(replica_id=self.replica_id, **request.identity), block_scope():
            # WARM: raised outside the try, so the queue re-queues it as an eviction.
            if self.cached:
                raise CachedActorError(f"Model actor {self.model_key} is cached (WARM).")

            request.respond(Status.RUNNING, "Your job has started running.")
            baselines = gpu_baselines(self.gpu_mem_bytes_by_id)
            exec_started = time.time()
            error = cause = None
            timings = {}
            try:
                try:
                    # Off the loop: a first adapter load can block on I/O.
                    await asyncio.to_thread(self.model._remoteable_set_env, request.env)
                    job = run_on_own_thread(
                        lambda: self.execute(request), name=f"execute-{request.id}"
                    )
                    kill = asyncio.create_task(self.kill_switch.wait())
                    with self.execution_scope(request):
                        done, pending = await asyncio.wait(
                            {job, kill},
                            timeout=self.execution_timeout,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    for task in pending:
                        task.cancel()

                    if job in done:
                        data, deserialize_ms = job.result()  # raises the block's error
                        exec_ms = elapsed_ms(exec_started)
                        per_device = gpu_peaks(baselines)
                        if per_device:
                            GPUMemMetric.update(per_device=per_device)
                        upload_started = time.time()
                        blob = await asyncio.to_thread(
                            self.prepare_result, request, data
                        )
                        # The future holds the result too; drop both before the upload.
                        data = job = done = None
                        # A program's result never rides inline: that response is
                        # torch.save'd, and its client would torch.load it.
                        pickled = (
                            bool(request.session_id)
                            and not getattr(request, "is_program", False)
                            and len(blob) <= ObjectStoreProvider.max_socket_result_bytes
                        )
                        result = blob if pickled else await asyncio.to_thread(
                            self.upload_bytes, request, blob
                        )
                        timings = {
                            "deserialize_ms": deserialize_ms,
                            "upload_ms": elapsed_ms(upload_started),
                        }
                        status = "completed"
                    else:
                        self.interrupt()
                        if kill not in done:
                            status = "timeout"
                            message = (
                                "Your job exceeded the execution timeout of "
                                f"{self.execution_timeout}s."
                            )
                        elif self.kill_reason == KILL_REASON_PREEMPTED:
                            status = "preempted"
                        else:
                            status = "cancelled"
                            message = (
                                "Your job was cancelled or preempted by the server."
                            )
                except Exception as exception:
                    if self.cached:
                        # The block failed on weights to_cache moved to CPU under it.
                        status, cause = "preempted", exception
                    else:
                        status, error = "error", exception
                        message = self.format_error(exception, request)

                if status != "completed":
                    exec_ms, per_device = elapsed_ms(exec_started), gpu_peaks(baselines)
                meta = request_meta(per_device, self.gpu_mem_bytes_by_id, exec_ms, error)
                if status == "completed":
                    request.respond(
                        Status.COMPLETED, "Your job has been completed.",
                        data=result, pickled=pickled, meta=meta,
                    )
                elif status != "preempted":
                    request.respond(Status.ERROR, message, meta=meta)
                self.report(status, exec_ms, exception=error, **timings)
                if status == "preempted":
                    raise CachedActorError(
                        f"Model actor {self.model_key} was cached (WARM) mid-execution."
                    ) from cause
            finally:
                # A failed block's traceback holds its tensors: drop it before cleanup.
                job = done = pending = error = cause = None
                try:
                    self.cleanup()
                except DEVICE_FAULTS:  # a sticky device fault: only a fresh CUDA context recovers
                    self.restart()

    def execute(self, request: "BackendRequestModel") -> "tuple[bytes, float]":
        """Worker-thread body: deserialize, run the block, torch.save the result.

        A program request is decoded and verified instead, and its result is a
        msgpack frame: no pickle either way. Autocast is thread-local, so
        ``execute_traced_block`` / ``execute_program_block`` enter it on this thread.
        """
        self.execution_ident = threading.current_thread().ident

        if request.is_program:
            prepared, deserialize_ms = prepare_program_block(
                self.model, request.payload, request.compress, self._program_cache
            )
            self.commit()
            return execute_program_block(self.model, prepared, self.dtype), deserialize_ms

        # BackendRequestModel's override, not nnsight's: it classifies every way this
        # can fail into a caller-facing RequestError, so there is nothing to catch here.
        tracer, deserialize_ms = prepare_traced_block(
            self.model,
            request.payload,
            request.compress,
            deserialize=BackendRequestModel.deserialize,
        )
        self.commit()
        saved = execute_traced_block(tracer, self.dtype)

        buffer = io.BytesIO()
        # torch.load never checks the CRC32, and this option is per thread.
        torch.serialization.set_crc32_options(False)
        torch.save(saved, buffer, pickle_module=cpu_pickle_module())
        return buffer.getvalue(), deserialize_ms

    def commit(self) -> None:
        """Runs between build and run; the TP actor releases its ranks here."""

    @contextlib.contextmanager
    def execution_scope(self, request: "BackendRequestModel"):
        """Context wrapping the raced wait. Captures the run's stdout and stderr,
        where ``warnings.warn`` writes, as LOG updates: both are process-global, so
        redirecting them on this (event-loop) thread covers the worker thread, and
        the restore runs here — off the thread that gets killed on timeout/cancel.

        Two streams, not one: each buffers a partial line until its newline, so
        sharing an instance would interleave half-written output from both.
        """
        out_stream = LogStream(request)
        err_stream = LogStream(request)
        try:
            with contextlib.redirect_stdout(out_stream):
                with contextlib.redirect_stderr(err_stream):
                    yield
        finally:
            out_stream.flush()
            err_stream.flush()

    def interrupt(self) -> None:
        """Interrupt the in-flight execution thread (best-effort; see kill_thread)."""
        thread = next(
            (t for t in threading.enumerate() if t.ident == self.execution_ident),
            None,
        )
        kill_thread(self.execution_ident)
        if thread is not None:
            thread.join(timeout=5.0)

    def format_error(
        self, exception: BaseException, request: "Optional[BackendRequestModel]" = None
    ) -> str:
        """Format an execution failure for the client.

        ``request`` is the failed request, when known: a program's failure (an
        out-of-memory error, say) is reported as its type and message, since a
        program has no frames of the user's and the traceback would show only the
        server's.
        """
        # A rejected request (unreadable payload, architecture mismatch) has no
        # user frames to show — report the sentence it already carries.
        if isinstance(exception, RequestError):
            return str(exception)
        if request is not None and getattr(request, "is_program", False):
            return f"{type(exception).__name__}: {exception}"

        tb = clean_traceback(exception.__traceback__)
        tb = filter_traceback(tb, lambda frame: frame.f_code.co_filename != __file__)
        return "".join(traceback.format_exception(type(exception), exception, tb))

    def error_name(self, exception: BaseException) -> str:
        """The name a failure is recorded under (``error_type`` in telemetry)."""
        return type(exception).__name__

    def report(
        self,
        status: str,
        exec_ms: Optional[float],
        *,
        exception: Optional[BaseException] = None,
        deserialize_ms: Optional[float] = None,
        upload_ms: Optional[float] = None,
    ) -> None:
        """Emit the per-request event log (for non-completed statuses) and the
        execution-time metric."""
        if status != "completed":
            # Runbooks grep these messages.
            message, level = {
                "cancelled": ("model execution cancelled", logging.WARNING),
                "preempted": ("model execution preempted; requeued", logging.WARNING),
                "timeout": ("model execution timed out", logging.WARNING),
                "error": ("model execution errored", logging.ERROR),
            }[status]
            event(
                logger, message, level=level, exc_info=exception,
                stage="running",
                error_type=self.error_name(exception) if exception else status,
                execution_timeout=(
                    self.execution_timeout if status == "timeout" else None
                ),
                exec_ms=exec_ms,
            )
        ExecutionTimeMetric.update(
            status=status, exec_ms=exec_ms,
            deserialize_ms=deserialize_ms, upload_ms=upload_ms,
        )

    async def cancel(self, reason: Optional[str] = None) -> None:
        """Request cancellation of the in-flight execution, if any (``reason``: see
        :data:`KILL_REASON_PREEMPTED`)."""
        if self.execution_ident is not None:
            self.kill_reason = reason
            self.kill_switch.set()

    def restart(self) -> None:
        """Kill this actor and let Ray restart it with a fresh CUDA context."""
        logger.warning(f"Restarting model actor for {self.model_key}")
        ray.kill(self.runtime_context.current_actor, no_restart=False)

    def cleanup(self) -> None:
        """Reclaim per-request memory once execution is done."""
        self.kill_switch.clear()
        self.kill_reason = None
        self.execution_ident = None
        self.model.interleaver.cancel()
        clear_sources(self.model)

        # Every card, not just the current one: a block that fails while a later
        # card still has kernels queued would otherwise have their memory freed
        # under them, an illegal memory access that fails the next request.
        for gpu_id in self.gpu_mem_bytes_by_id:
            torch.cuda.synchronize(gpu_id)
        gc.collect()
        torch.cuda.empty_cache()

    def prepare_result(self, request: "BackendRequestModel", data: bytes) -> bytes:
        """Compress a serialized result (``torch.save`` output) and meter its size.

        Shared by both routes back to the client, so a result is byte-identical
        whether it travels over the socket or through the object store.
        """
        # zstd level 1: near-lz4 speed with a better ratio.
        if request.compress:
            data = zstandard.ZstdCompressor(level=1).compress(data)

        RequestResponseSizeMetric.update(
            response_bytes=len(data), compressed=request.compress
        )

        return data

    def upload_bytes(self, request: "BackendRequestModel", data: bytes) -> str:
        """Stage a prepared result blob in the object store and presign a GET."""
        key = f"{request.id}.pt"
        ObjectStoreProvider.put(key, data)

        return ObjectStoreProvider.presigned_get(key)


@ray.remote(num_cpus=1, max_restarts=-1)
class ModelActor(BaseModelDeployment):
    """The default Ray actor class deployed for a model replica."""

    pass
