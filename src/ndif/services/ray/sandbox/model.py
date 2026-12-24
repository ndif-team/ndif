"""Model deployment that runs user code in a separate process (no VM).

Subclasses :class:`BaseModelDeployment`: the model still loads on the host (so
the base's caching/lifecycle are unchanged), but the request's traced block is
deserialized and executed in a pooled runner process. The intervention code runs
there while the forward pass runs here, interleaved over the socket.

What this module owns is the *actor* half: the runner pool, the request
lifecycle, and turning a runner's failure into a client-facing error. The half
that actually drives the model for a runner — proxies, interleaving, control
events — is [`driver.py`](driver.py), which knows nothing about Ray or requests.

The block and the model share GPU memory (``share.py``), so a sandboxed request
needs the model on a GPU. A model on the CPU refuses it (`UntrustedOnCPUError`).

A ``program_ir`` request never reaches a runner: it carries no Python, and is
verified and run in-process (`_runs_in_process`).
"""

import contextlib
import logging
import os
import threading
from typing import TYPE_CHECKING, Any, Dict, Optional

import ray
import torch

from nnsight.schema.response import Status

from ....common.errors import UntrustedOnCPUError
from ..deployments.modeling.base import BaseModelDeployment
from .driver import RunnerError, SandboxDriver
from .host import Pool
from .messages import Payload

if TYPE_CHECKING:
    from ....common.schema.request import BackendRequestModel

logger = logging.getLogger("ndif.modeling")

# How long a request that ended without its runner's word waits for the runner
# to exit before this actor frees the memory the two shared. A killed runner is
# gone in 160 to 260 ms (measured on A100s). Bounded, because a process stuck
# in the kernel cannot be waited out, and the replica has to go on serving.
RUNNER_EXIT_SECONDS = 5.0


# How many runners to keep pre-warmed per model actor.
#
# A refill is a fork of the pool's template (`host.Template`), ready in ~30 ms,
# or ~0.5 s more with `NDIF_SANDBOX_PRELOAD_CUDA`. The default is sized for a
# pool whose template cannot run, which starts each runner from nothing: ~4 s
# (python + torch + nnsight import + meta model) against ~0.7 s for a request,
# measured on a g4dn.xlarge. Refills run concurrently, one thread each, so that
# pool keeps up with a saturated queue only if it holds at least start-up /
# request time ~= 6.
#
# The costs of raising it, measured with Llama-3.1-8B on 2026-11-21: a forked
# runner adds ~125 MB (PSS) to the template's ~240 MB, where one started from
# nothing holds ~580 MB; with CUDA preloaded each also holds ~0.5 GB of the card.
# On a memory-tight node, or with many models resident at once, turn this down.
DEFAULT_POOL_SIZE = int(os.environ.get("NDIF_SANDBOX_POOL_SIZE", "7"))

# Whether the "trusted" tag still sends a pickled trace in-process. Off ("0", or
# anything but 1/true/yes/on) leaves verified `program_ir` requests as the only
# code that runs next to the weights: every pickled trace, trusted or not, goes
# to a runner. A misspelled value turns it off rather than on.
ALLOW_TRUSTED_PICKLE = os.environ.get(
    "NDIF_ALLOW_TRUSTED_PICKLE", "1"
).strip().lower() in ("1", "true", "yes", "on")


def _runs_in_process(request: "BackendRequestModel") -> bool:
    """Whether a request skips the runner and runs in this actor.

    A program always does: it is decoded without unpickling and verified
    before it runs (``prepare_program_block``), whoever sent it. A pickled
    trace does only when trusted, and only while ``ALLOW_TRUSTED_PICKLE``.
    """
    return request.is_program or (request.trusted and ALLOW_TRUSTED_PICKLE)


class SandboxModelDeployment(BaseModelDeployment):
    """Loads the model on the host; runs user code in a process pool."""

    def __init__(
        self, *args: Any, pool_size: Optional[int] = None, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self.open_pool(pool_size, device=next(iter(self.gpu_mem_bytes_by_id), 0))

    def open_pool(self, pool_size: Optional[int] = None, device: int = 0) -> None:
        """Warm a pool of runners for this actor.

        ``device`` is the card the model starts on, where a runner that starts
        CUDA early starts it.
        """
        self.pool = Pool(
            size=DEFAULT_POOL_SIZE if pool_size is None else pool_size,
            # The pool's template builds a meta model from this key, so a
            # runner's persistent-id map has the same paths as the tree this
            # actor loaded. The key carries whether the checkpoint's own code may
            # run, so that build is the actor's build by construction.
            model_key=self.model_key,
            device=device,
        )
        # The runner currently executing (fresh per request), tracked so run() can
        # stop it to interrupt a timed-out or cancelled request.
        self.execution_sandbox = None

    def run_in_runner(
        self, request: "BackendRequestModel"
    ) -> "tuple[bytes, float | None]":
        """Hand a runner the block and drive the model until it finishes."""
        if not any(device.type == "cuda" for device in self.model.devices):
            raise UntrustedOnCPUError()
        # `kill` is gated on this: it is how the actor knows a request is in
        # flight at all. Without it a cancel or a preempt is silently dropped and
        # the block runs to completion.
        self.execution_ident = threading.current_thread().ident
        sandbox = self.pool.acquire()
        self.execution_sandbox = sandbox
        link = sandbox.connection()
        # Whether the runner said the request was over, with `End` or with
        # `Failed`. It synchronizes its GPUs before it sends either, so it has
        # no work outstanding on the memory it shares with this actor.
        settled = False
        try:
            # The dtype rides along because the runner has no *loaded* model to
            # ask, and runs the block under the same autocast bracket this actor
            # would. The env rides along for the opposite reason: the runner does
            # have a weightless model, and the env can reshape its tree (a PEFT
            # adapter), which the ids in the payload are about to be resolved
            # against. The base applied the same dict to this actor's model
            # moments ago.
            #
            # The memory limit is what the budget leaves after the weights, the
            # room a trusted block has for its own tensors and the forward's.
            link.send(
                Payload(
                    request.payload,
                    request.compress,
                    str(self.dtype),
                    request.env,
                    {
                        gpu_id: budget - torch.cuda.memory_allocated(gpu_id)
                        for gpu_id, budget in self.gpu_mem_bytes_by_id.items()
                    },
                )
            )
            driver = SandboxDriver(
                self.model,
                self.dtype,
                # The one thing a driver can't know: where a runner's stdout
                # goes. Here it is this request's client.
                on_log=lambda text: request.respond(Status.LOG, text),
            )
            result = driver.pump(link)
            settled = True
            return result
        except RunnerError:
            settled = True
            raise
        finally:
            if not settled:
                # A timeout, a cancel, a runner that died, or a failure on this
                # side. The runner can have kernels queued that write to this
                # actor's tensors, and closing the link frees them for reuse:
                # a late write would land in another request's values. So the
                # runner is killed and gone first.
                sandbox.stop()
                if not sandbox.wait(RUNNER_EXIT_SECONDS):
                    logger.warning(
                        "sandbox: a killed runner had not exited after "
                        f"{RUNNER_EXIT_SECONDS:.0f} s; freeing the memory it shared anyway"
                    )
            # Also lets go of every tensor the runner was holding.
            link.close()

    def execution_scope(self, request: "BackendRequestModel"):
        # An in-process request uses the base's stdout capture. A sandboxed one
        # forwards stdout as `Print` messages instead (see
        # `SandboxDriver.pump`), so there's nothing to wrap here.
        if _runs_in_process(request):
            return super().execution_scope(request)
        return contextlib.nullcontext()

    def format_error(self, exception, request=None):
        # A user-block failure arrives as RunnerError with its traceback already
        # formatted in the runner (tracebacks don't survive serialization).
        # Host-side failures fall back to the base.
        if isinstance(exception, RunnerError):
            return str(exception)
        return super().format_error(exception, request)

    def error_name(self, exception):
        # A RunnerError is transport, not a cause: the block failed in the
        # runner and the terminal exception's type name rode over the socket
        # with the formatted traceback. Record that name, so the same mistake
        # counts under the same error_type whether or not it was sandboxed —
        # trusted said OutOfOrderError where untrusted said RunnerError (#280).
        if isinstance(exception, RunnerError) and exception.cause_type:
            return exception.cause_type
        return super().error_name(exception)

    def cleanup(self) -> None:
        # Fresh process per request: discard the runner, then do the base reset.
        self.discard_sandbox()
        super().cleanup()

    def restart(self) -> None:
        # The actor is about to be killed; the runner would outlive the socket it
        # is holding otherwise (die_with_parent gets it eventually, this is
        # immediate).
        self.discard_sandbox()
        super().restart()

    def discard_sandbox(self) -> None:
        """Stop the request's runner (idempotent — ``stop`` checks the process)."""
        if self.execution_sandbox is not None:
            self.execution_sandbox.stop()
            self.execution_sandbox = None

    def close(self) -> None:
        self.pool.close()


    async def to_cache(self) -> None:
        await super().to_cache()
        # A parked replica serves nothing, so it keeps no runners waiting. They
        # hold host memory, and with preload a CUDA context each on a card
        # this replica has just given up.
        self.pool.close()

    def from_cache(self, gpu_mem_bytes_by_id: Dict[int, int]) -> None:
        # A new pool, opened first so its runners start while the weights move.
        # The cards may have changed, so its runners are told the new first one.
        self.open_pool(self.pool.size, device=next(iter(gpu_mem_bytes_by_id), 0))
        super().from_cache(gpu_mem_bytes_by_id)

    def interrupt(self) -> None:
        # Stopping the runner unblocks the host thread if it's parked on the socket;
        # the base's kill_thread covers it running the forward pass in Python.
        # An injection that lands late is harmless: see run_on_own_thread.
        thread = next(
            (t for t in threading.enumerate() if t.ident == self.execution_ident),
            None,
        )
        if self.execution_sandbox is not None:
            self.execution_sandbox.stop()
        super().interrupt()
        # `stop` does not wait for the runner to exit (the request's own thread
        # does, in `run_in_runner`), and the host thread is inside the forward
        # until it sees the socket close. The next request
        # must not start on this model before that thread has left it:
        # unwinding late, it cancels the next request's workers, whose saves
        # are then missing from a result that reports success. Bounded,
        # because a thread inside a native call cannot be interrupted.
        if thread is not None:
            thread.join(timeout=5.0)

    def execute(self, request: "BackendRequestModel") -> "tuple[bytes, float | None]":
        """Worker-thread body: run the request's block in a fresh runner.

        A program, or a trusted trace while ``ALLOW_TRUSTED_PICKLE``, skips the
        sandbox and runs in-process via the base (see :func:`_runs_in_process`);
        anything else goes to a runner. A program therefore runs on a model on
        the CPU too, where a runner could not.

        The block's random numbers are not seeded: two identical requests are
        *meant* to draw differently.
        """
        if _runs_in_process(request):
            return super().execute(request)
        return self.run_in_runner(request)


@ray.remote(num_cpus=1, max_restarts=-1)
class SandboxModelActor(SandboxModelDeployment):
    """Ray actor that runs user code in a separate process."""

    pass
