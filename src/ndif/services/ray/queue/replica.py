"""Replica abstraction for the per-model Processor pool.

A ``Replica`` wraps a single model actor: it owns the worker asyncio.Task that
pulls from the shared per-model queue and dispatches each request to the actor.
It holds a back-reference to its ``Processor`` and drives its own membership —
when the worker task ends it removes itself from the Processor's pool and asks
the Processor to re-provision if work remains.

A Replica is "dropped" once its worker task is done (or never started); there is
no separate flag to keep in sync. The two ways a worker ends are:

  - an eviction (the actor was reclaimed / moved to CPU cache out from under us),
    in which case the in-flight request is handed back to the *front* of the
    Processor's queue rather than errored, so a sibling replica (or a freshly
    re-provisioned one) can pick it up; and
  - a deliberate ``cancel`` (a purge after a failed provision), which errors
    the in-flight request.

An operator kill (``kill``) is not one of them: it stops the request on the
actor and leaves the worker running.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Dict, Optional, Tuple

from ray.exceptions import ActorDiedError, ActorUnavailableError

from ....common import runtime_limit
from ....common.providers.ray import (
    CachedActorError,
    controller_handle,
    model_handle,
)
from ....common.schema import Status
from ....common.schema.controller import DeployResponse, DeploymentConfig
from ....common.schema.request import BackendRequestModel
from ....common.telemetry import bind, elapsed_ms, error_type_name, event
from ....common.types import MODEL_KEY, REPLICA_ID

if TYPE_CHECKING:
    from .processor import Processor

logger = logging.getLogger("ndif.queue.replica")


# Exceptions that all mean "this replica is no longer serving; treat as
# evicted", detected by type rather than message string:
#   - ValueError       : actor lookup failed (there is no such actor).
#   - ActorDiedError   : the actor process died / was killed.
#   - CachedActorError : actor alive but moved to CPU cache (WARM).
EVICTED_ERRORS = (ValueError, ActorDiedError, CachedActorError)


class DeploymentError(Exception):
    """A deploy the controller refused, carrying the reason it gave.

    Distinct from an arbitrary failure during provisioning so the queue can tell
    "the cluster explained why this cannot be deployed" from "something broke on
    the way there". The former is safe — and useful — to show the caller: these
    messages say things like `CANT_ACCOMMODATE: placed 0 of 1 new replicas` or
    HuggingFace's own "Repository Not Found ... make sure you specified the
    correct `repo_id`". The latter is an internal fault the caller can do
    nothing with, and keeps the generic message.
    """


class Replica:
    """A single model-actor replica serving requests for one ``model_key``."""

    def __init__(
        self,
        model_key: MODEL_KEY,
        replica_id: REPLICA_ID,
        processor: "Processor",
    ) -> None:
        """Initialize a Replica.

        Args:
            model_key: The model this Replica serves.
            replica_id: The controller-assigned id of the backing actor.
            processor: The owning Processor; the Replica reads its shared queue
                and drives its own pool membership through it.
        """
        self.model_key = model_key
        self.replica_id = replica_id
        self.processor = processor
        self.queue = processor.queue

        self.task: Optional[asyncio.Task] = None

        # How many requests the actor runs at once. `wait` reads it from the actor.
        self.capacity = 1
        # The requests sent to the actor and not yet answered, by id, each with
        # when it was sent and the task dispatching it.
        self.running: Dict[str, Tuple[BackendRequestModel, float, asyncio.Task]] = {}
        # Set when a request finishes or `capacity` changes (see `room`).
        self.changed = asyncio.Event()

    @property
    def dropped(self) -> bool:
        """Whether this replica is no longer serving (worker done / unstarted)."""
        return self.task is None or self.task.done()

    @property
    def busy(self) -> bool:
        """Whether the replica is currently executing a request."""
        return bool(self.running)

    @classmethod
    async def provision(cls, model_key: MODEL_KEY, processor: "Processor") -> "Replica":
        """Ask the controller to deploy one replica and wrap it.

        ``DeploymentConfig.replicas`` is additive controller-side, so this adds
        one more replica for ``model_key`` and returns a Replica bound to its
        id. Raises if the controller reports a deploy error; the actor may
        still be loading (``wait`` blocks on it).
        """
        # `scale`, not `deploy`: this call knows nothing about how the model is
        # served and has no business deciding. Adding capacity should add more of
        # what is already running -- a sharded model stays sharded -- and the
        # controller fills that in from a live replica. With none running there is
        # nothing to copy and this behaves exactly as a bare deploy did. Whether
        # the model runs its own repo code is in the key, and whether this
        # caller may deploy such a key was checked by the processor already.
        response: DeployResponse = await controller_handle().scale.remote(
            model_key, 1, DeploymentConfig()
        )

        result = response.results[model_key]
        if result.error:
            raise DeploymentError(result.error)

        return cls(model_key, result.replicas[0], processor)

    @classmethod
    async def deploy(cls, model_key: MODEL_KEY, processor: "Processor") -> "Replica":
        """Provision a fresh replica, register it, wait for ready, and start it.

        Registers with the Processor *before* the worker starts so it counts
        against the pool (autoscaling / dedupe) while coming up; on a setup
        failure it de-registers before propagating.
        """
        replica = await cls.provision(model_key, processor)
        # A parked replica comes back under the id it had, so the pool may
        # already hold it. One worker per replica.
        if replica.replica_id in processor.replicas:
            return processor.replicas[replica.replica_id]
        processor.replicas[replica.replica_id] = replica
        try:
            await replica.wait()
        except Exception:
            processor.replicas.pop(replica.replica_id, None)
            raise
        replica.start()
        return replica

    async def wait(self) -> None:
        """Block until the backing actor is ready to serve.

        ``__ray_ready__`` returns once the constructor has finished, however long
        that takes. The one failure that means "not yet" is
        ``ActorUnavailableError``: the actor is restarting, and a call made
        while it is can raise at once instead of waiting out the restart, so it
        has to be polled.

        Anything else propagates to the caller, which reports it. That includes
        ``ValueError`` from the lookup: a name is registered when the actor is
        created, before ``deploy`` returns, and stays registered through
        restarts, so a failed lookup means the replica is gone for good.
        """
        while True:
            try:
                handle = model_handle(self.model_key, self.replica_id)
                await handle.__ray_ready__.remote()
                self.capacity = await handle.capacity.remote()
                self.changed.set()
                return
            except ActorUnavailableError:
                await asyncio.sleep(1)

    def start(self) -> None:
        """Spawn the worker task pulling from the shared queue."""
        self.task = asyncio.create_task(self.worker())

    async def room(self) -> None:
        """Wait until the actor can take another request."""
        while len(self.running) >= self.capacity:
            self.changed.clear()
            await self.changed.wait()

    async def worker(self) -> None:
        """Pull requests and dispatch them, ``capacity`` at once, until dropped.

        Each dispatch is a task of its own. On an eviction ``dispatch`` sets
        ``self.task = None`` (having handed its request back to the front of the
        queue) and cancels this task. However it exits, the ``finally`` drops
        this replica from the pool and asks the Processor to re-provision if
        requests are still waiting.
        """
        try:
            while not self.dropped:
                request = await self.queue.get()
                # No await before the request is in `running`: a worker
                # cancelled in between would lose it. The task keeps the binding.
                with bind(replica_id=self.replica_id, **request.identity):
                    task = asyncio.create_task(self.dispatch(request))
                self.running[request.id] = (request, time.time(), task)
                # Everyone still queued has moved up a place.
                await self.processor.reply()
                await self.room()
        finally:
            self.processor.replicas.pop(self.replica_id, None)
            if not self.processor.queue.empty():
                event(
                    logger,
                    f"Replica {self.model_key}[{self.replica_id}] exited with "
                    f"{self.processor.queue.qsize()} request(s) queued; "
                    f"ensuring a replica.",
                    level=logging.WARNING,
                    model_key=self.model_key,
                    replica_id=self.replica_id,
                    queue_size=self.processor.queue.qsize(),
                    event_type="reprovision",
                )
                self.processor.ensure_started()
            else:
                self.processor.mark_idle()

    async def dispatch(self, request: BackendRequestModel) -> None:
        """Send one request to the actor and surface any failures.

        On an eviction the in-flight request is handed back to the *front* of
        the Processor's queue (``enqueue(prepend=True)``) and this replica is
        dropped (``self.task = None``, and the worker cancelled). A
        ``CancelledError`` (deliberate cancel) errors the request and re-raises.
        Other exceptions error the request, and the worker keeps serving.

        A request whose user ran out of runtime while it was queued is errored
        without reaching the actor; one the actor ran to its end is charged the
        time it took.
        """
        # The worker's entry, or this one when called without a worker.
        started_at = self.running.setdefault(
            request.id, (request, time.time(), asyncio.current_task())
        )[1]

        try:
            refusal = await runtime_limit.refusal(request.email, request.tags)
            if refusal:
                await request.arespond(Status.ERROR, refusal)
                return

            handle = model_handle(self.model_key, self.replica_id)

            await request.arespond(
                Status.DISPATCHED,
                "Your job has been sent to the model deployment.",
            )

            await handle.run.remote(request)

            await runtime_limit.charge(
                request.email, request.tags, time.time() - started_at
            )

        except asyncio.CancelledError:
            # The worker task was cancelled mid-dispatch (a purge after a failed
            # provision). CancelledError inherits
            # BaseException, so the ``except Exception`` below would NOT catch
            # it — without this branch the user is stuck on DISPATCHED forever.
            # Surface an error, then re-raise to exit.
            await request.arespond(
                Status.ERROR,
                "Replica was evicted while processing your request. Sorry for "
                "the inconvenience. Please try again later.",
            )
            event(
                logger,
                "request errored: cancelled mid-dispatch",
                level=logging.WARNING,
                stage="running",
                error_type="cancelled",
                exec_ms=elapsed_ms(started_at),
            )
            raise

        except Exception as e:
            if isinstance(e, EVICTED_ERRORS):
                # The replica is gone (lookup failure, actor died, or moved to
                # CPU cache). Drop this replica (task -> None ends the worker
                # loop) and hand the in-flight request back to the front of the
                # queue for a sibling or a freshly re-provisioned replica.
                worker, self.task = self.task, None
                await self.processor.enqueue(request, prepend=True)
                event(
                    logger,
                    f"Replica {self.model_key}[{self.replica_id}] evicted "
                    f"({type(e).__name__}) — re-queueing request, dropping from pool.",
                    level=logging.WARNING,
                    stage="running",
                    error_type=f"evicted:{error_type_name(e)}",
                    exec_ms=elapsed_ms(started_at),
                )
                if worker is not None:
                    worker.cancel()
                return
            await request.arespond(
                Status.ERROR,
                "Error submitting request to model deployment. "
                "Please try again later. Sorry for the inconvenience.",
            )
            event(
                logger,
                "request errored during execution",
                level=logging.ERROR,
                exc_info=True,
                stage="running",
                error_type=error_type_name(e),
                exec_ms=elapsed_ms(started_at),
            )

            if isinstance(e, ActorUnavailableError):
                # The actor killed itself to recover from an unrecoverable CUDA
                # fault (``modeling.base.restart``) and Ray is bringing the same
                # replica back (``max_restarts=-1``). Not an eviction: nothing to
                # re-queue and nothing to drop.
                #
                # This request is already errored above, but the worker would
                # otherwise loop straight on to the next one and error that too,
                # burning through the queue for as long as the reload takes. Park
                # until the replica is serving again — queued requests just wait,
                # and a deliberate cancel still unwinds us because CancelledError
                # propagates through ``wait``.
                restart_started = time.time()
                # Nothing more is sent until the actor is back: `wait` reads
                # its capacity again.
                self.capacity = 0
                await self.wait()
                event(
                    logger,
                    f"Replica {self.model_key}[{self.replica_id}] restarted "
                    f"and ready.",
                    level=logging.WARNING,
                    stage="restart",
                    event_type="replica_restarted",
                    exec_ms=elapsed_ms(restart_started),
                )

        finally:
            self.running.pop(request.id, None)
            self.changed.set()

    async def cancel(self, message: Optional[str] = None) -> None:
        """Cancel the worker task, erroring any in-flight request.

        Idempotent. The worker's ``finally`` runs even under cancellation, so
        the Processor still sees this replica drop itself. If requests are in
        flight, error them here — a teardown only notifies *queued* requests via
        ``Processor.reply``; the running ones would otherwise hang. Only the
        dispatches are cancelled: a live actor runs the blocks to completion.
        """
        for request, _, task in list(self.running.values()):
            with bind(replica_id=self.replica_id):
                await request.arespond(
                    Status.ERROR,
                    message
                    or "Replica was evicted while processing your request. "
                    "Sorry for the inconvenience. Please try again later.",
                )
            task.cancel()

        if self.task is not None and not self.task.done():
            self.task.cancel()

    async def kill(self, request_id: str, message: str) -> None:
        """Stop an in-flight request on the actor (``ndif kill``).

        Errors the request to its user, then asks the actor to stop it. The
        worker is left alone, so the replica stays in the pool. The actor
        ignores a cancel that reaches it before the block has begun, so the
        cancel is repeated until the dispatch returns. If the actor has not
        stopped the request after a few seconds this stops asking, and the
        replica takes its next request whenever the actor does return.
        """
        if request_id not in self.running:
            return
        request = self.running[request_id][0]
        with bind(replica_id=self.replica_id):
            await request.arespond(Status.ERROR, message)

        # An actor that runs one request at a time cancels whichever is in
        # flight: the race we accept is that this one finished in between and
        # the next one is cancelled.
        for _ in range(50):
            if request_id not in self.running:
                return
            try:
                handle = model_handle(self.model_key, self.replica_id)
                await asyncio.wait_for(
                    handle.cancel.remote(request_id=request_id), 5
                )
            except Exception as e:
                event(
                    logger,
                    f"could not cancel on the actor ({error_type_name(e)})",
                    level=logging.WARNING,
                    model_key=self.model_key,
                    replica_id=self.replica_id,
                    request_id=request.id,
                )
                return
            await asyncio.sleep(0.1)
