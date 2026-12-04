"""The model actor that serves a model through nnsight's vLLM integration.

Every other actor runs one request at a time, in the process that holds the
weights. This one holds a vLLM engine and runs many at once: each request's
block runs on a thread of its own, as in the base actor, and the prompts it
traces join whatever the engine is batching.

A request's interventions run inside the engine's process, next to the weights
and to every other request's activations, so only trusted requests are served.

This module imports without vLLM. The controller resolves the class to create
the actor, and the actor may run under another Python than the controller
(``NDIF_VLLM_PYTHON``).
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import copy
import gc
import itertools
import json
import linecache
import logging
import os
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING, Any, Dict, Optional

import psutil
import ray
import torch

from nnsight.tracing.globals import BLOCKS, SOURCES

from ....common.errors import UntrustedOnVLLMError
from ....common.metrics import ModelLoadTimeMetric
from ....common.schema.request import BackendRequestModel
from ....common.telemetry import elapsed_ms
from ....common.types import MODEL_KEY
from ..deployments.modeling.base import BaseModelDeployment

if TYPE_CHECKING:
    from nnsight.modeling.vllm import VLLM

logger = logging.getLogger("ndif.modeling")

# `deserialize` registers a block under its client's file name for a moment.
NAMING = threading.Lock()
BLOCK_IDS = itertools.count()

# Kills the processes named after the first once the first is gone.
REAPER = """
import os, signal, sys, time
parent, *engine = map(int, sys.argv[1:])
while os.getppid() == parent:
    time.sleep(1)
for pid in engine:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
"""


class VLLMModelDeployment(BaseModelDeployment):
    """A model actor whose model is a vLLM engine. See module docstring."""

    # An engine's weights cannot be moved to the CPU and back.
    CACHEABLE = False

    # vLLM pins torch and transformers, so its actor can need its own Python.
    RUNTIME_ENV = (
        {"py_executable": os.environ["NDIF_VLLM_PYTHON"]}
        if os.environ.get("NDIF_VLLM_PYTHON")
        else {}
    )

    # Requests overlap, and `block_scope` restores the caches they all use.
    # `deserialize` and `cleanup` keep each request's entries apart instead.
    block_scope = staticmethod(contextlib.nullcontext)

    #: The suffix of this request's file name, on a request's copy (see `run`).
    block: Optional[str] = None
    #: Whether this request was stopped, on a request's copy.
    interrupted = False

    def __init__(
        self,
        model_key: MODEL_KEY,
        execution_timeout: Optional[float] = None,
        gpu_mem_bytes_by_id: Optional[Dict[int, int]] = None,
        dtype: str = "bfloat16",
        **kwargs: Any,
    ) -> None:
        self.gpus = dict(gpu_mem_bytes_by_id or {})
        # The engine's processes inherit this. Inside them, and here, a device
        # index is a position in this list.
        os.environ["CUDA_VISIBLE_DEVICES"] = ",".join(str(i) for i in sorted(self.gpus))
        # Each running request's copy of this object, by request id (see `run`).
        self.flights: Dict[str, VLLMModelDeployment] = {}

        # The base's per-GPU bookkeeping reads this process's CUDA counters,
        # and the model's memory is the engine's.
        super().__init__(
            model_key,
            execution_timeout=execution_timeout,
            gpu_mem_bytes_by_id={},
            dtype=dtype,
            **kwargs,
        )

    def load_from_disk(self) -> "VLLM":
        """Build the engine on the assigned GPUs, with their reservation as its memory.

        ``NDIF_VLLM_ENGINE_ARGS`` (a JSON object) is passed to the engine and
        overrides what is derived here.
        """
        from nnsight.modeling.mixins.remotable import Remotable

        started_at = time.time()

        args: Dict[str, Any] = {"dtype": self.dtype_name}
        if self.gpus:
            total = torch.cuda.get_device_properties(0).total_memory
            args["tensor_parallel_size"] = len(self.gpus)
            # vLLM fills this share of each card with the weights and its KV
            # cache. A tenth of the reservation is left for what interventions
            # allocate, which vLLM does not count.
            args["gpu_memory_utilization"] = min(
                1.0, 0.9 * min(self.gpus.values()) / total
            )
        args.update(json.loads(os.environ.get("NDIF_VLLM_ENGINE_ARGS") or "{}"))

        # Built on the actor's event loop, which is where the engine answers.
        model = Remotable.from_model_key(
            self.model_key, mode="async", dispatch=True, **args
        )

        # vLLM's processes outlive a parent that is killed, with the GPU memory
        # they hold, and Ray kills this actor to remove or restart it.
        engine = [str(child.pid) for child in psutil.Process().children()]
        subprocess.Popen([sys.executable, "-c", REAPER, str(os.getpid()), *engine])

        logger.info(f"Loaded {self.model_key} into vLLM on GPUs {sorted(self.gpus)}")
        ModelLoadTimeMetric.update(
            duration_ms=elapsed_ms(started_at),
            load_type="initial",
            num_gpus=len(self.gpus),
        )
        return model

    def capacity(self) -> int:
        """The engine's own limit on requests in flight, or on sequences per step."""
        limits = self.model.vllm_entrypoint.scheduler_config
        return limits.max_num_queued_reqs or limits.max_num_seqs

    async def to_cache(self) -> None:
        raise NotImplementedError("a vLLM replica cannot be parked (HOT->WARM).")

    def from_cache(self, gpu_mem_bytes_by_id: Dict[int, int]) -> None:
        raise NotImplementedError("a vLLM replica is never cached; see to_cache.")

    # -- one request -------------------------------------------------------

    async def run(self, request: "BackendRequestModel") -> None:
        """Run a request on a copy of this object.

        The base runs one request at a time and keeps its kill switch, the
        reason and its thread on the actor. A copy gives each request its own
        while the others run, and shares the engine.
        """
        flight = copy.copy(self)
        flight.kill_switch = asyncio.Event()
        flight.kill_reason = flight.execution_ident = None
        self.flights[request.id] = flight
        try:
            await BaseModelDeployment.run(flight, request)
        finally:
            del self.flights[request.id]
            if flight.interrupted:
                await self.probe()

    def execute(self, request: "BackendRequestModel") -> "tuple[bytes, float]":
        if not request.trusted:
            raise UntrustedOnVLLMError()
        return super().execute(request)

    def deserialize(
        self, payload: bytes, persistent_objects: dict, compress: bool = False
    ) -> Any:
        """Read the request's block, and give it a file name of its own.

        nnsight finds the blocks nested in a received block by its file name, in
        caches the whole process shares, and two requests from one file can run
        here at once.
        """
        with NAMING:
            tracer = BackendRequestModel.deserialize(
                payload, persistent_objects, compress=compress
            )
            filename = tracer.info.code.co_filename
            lines = linecache.cache.pop(filename)[2]

        self.block = f" [{next(BLOCK_IDS)}]"
        name, source = filename + self.block, "".join(lines)
        linecache.cache[name] = (len(source), None, lines, name)
        tracer.info.code = compile(source, name, "exec").replace(
            co_name=tracer.info.code.co_name
        )
        # A trace's block is sent on to the engine as source, read off this.
        tracer.node = ast.parse(source)
        return tracer

    def execution_scope(self, request: "BackendRequestModel"):
        # stdout is the process's, and several requests run in it. A block's
        # prints are not sent back.
        return contextlib.nullcontext()

    def interrupt(self) -> None:
        # Stopping the thread aborts its requests on the engine (nnsight).
        self.interrupted = True
        super().interrupt()

    def format_error(self, exception: BaseException) -> str:
        text = super().format_error(exception)
        return text.replace(self.block, "") if self.block else text

    def cleanup(self) -> None:
        """Drop what this request registered. The others are still running."""
        if self.block:
            for cache in (linecache.cache, SOURCES):
                for name in [name for name in list(cache) if name.endswith(self.block)]:
                    cache.pop(name, None)
            for key in [key for key in list(BLOCKS) if key[0].endswith(self.block)]:
                BLOCKS.pop(key, None)

        gc.collect()
        torch.cuda.empty_cache()

        if self.model.vllm_entrypoint.errored:
            self.restart()

    async def cancel(
        self, reason: Optional[str] = None, request_id: Optional[str] = None
    ) -> None:
        """Cancel one running request, or all of them."""
        for running_id, flight in list(self.flights.items()):
            if request_id in (None, running_id):
                await BaseModelDeployment.cancel(flight, reason)

    async def probe(self) -> None:
        """Restart the replica if the engine has stopped answering.

        An engine stuck in one request's code serves none of the others, and
        only ending its process stops that code.
        """
        try:
            await asyncio.wait_for(
                self.model.vllm_entrypoint.collective_rpc("nnsight_request_count"), 30
            )
        except Exception:
            logger.exception(f"The vLLM engine for {self.model_key} does not answer")
            self.restart()

    def restart(self) -> None:
        """Stop the engine's processes before letting Ray restart this actor."""
        with contextlib.suppress(Exception):
            self.model.vllm_entrypoint.shutdown()
        super().restart()


@ray.remote(num_cpus=1, max_restarts=-1)
class VLLMModelActor(VLLMModelDeployment):
    """The deployable vLLM actor."""

    pass
