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
from typing import TYPE_CHECKING, Optional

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
from ....common.telemetry import elapsed_ms, error_type_name, event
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

        self.current_request: Optional[BackendRequestModel] = None
        self.current_started_at: Optional[float] = None

    @property
    def dropped(self) -> bool:
        """Whether this replica is no longer serving (worker done / unstarted)."""
        return self.task is None or self.task.done()

    @property
    def busy(self) -> bool:
        """Whether the replica is currently executing a request."""
        return self.current_request is not None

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

        The controller brings a parked replica back under the id it had, so the
        pool may hold this one already: its worker has not noticed the eviction
        yet, or a ``start`` adopted it while this call was out. That replica is
        returned as it is. A second worker on it would run two requests on one
        actor at once.
        """
        replica = await cls.provision(model_key, processor)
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
                return
            except ActorUnavailableError:
                await asyncio.sleep(1)

    def start(self) -> None:
        """Spawn the worker task pulling from the shared queue."""
        self.task = asyncio.create_task(self.worker())

    async def worker(self) -> None:
        """Pull requests and dispatch them until dropped.

        On an eviction ``dispatch`` sets ``self.task = None`` (having handed the
        in-flight request back to the front of the queue), so the loop condition
        flips and the worker falls out. However it exits, the ``finally`` drops
        this replica from the pool and asks the Processor to re-provision if
        requests are still waiting. It drops its own entry only: by then the id
        can belong to a Replica registered after this one was evicted.
        """
        try:
            while not self.dropped:
                request = await self.queue.get()
                await self.dispatch(request)
        finally:
            if self.processor.replicas.get(self.replica_id) is self:
                del self.processor.replicas[self.replica_id]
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
        dropped (``self.task = None``) so the worker loop exits. A
        ``CancelledError`` (deliberate cancel) errors the request and re-raises.
        Other exceptions error the request, and the worker keeps serving.

        A request whose user ran out of runtime while it was queued is errored
        without reaching the actor; one the actor ran to its end is charged the
        time it took.
        """
        self.current_request = request
        self.current_started_at = time.time()
        request.replica_id = self.replica_id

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
                request.email, request.tags, time.time() - self.current_started_at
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
                model_key=self.model_key,
                replica_id=self.replica_id,
                request_id=request.id,
                api_key=request.api_key,
                email=request.email,
                stage="running",
                error_type="cancelled",
                exec_ms=elapsed_ms(self.current_started_at),
            )
            raise

        except Exception as e:
            if isinstance(e, EVICTED_ERRORS):
                # The replica is gone (lookup failure, actor died, or moved to
                # CPU cache). Drop this replica (task -> None ends the worker
                # loop) and hand the in-flight request back to the front of the
                # queue for a sibling or a freshly re-provisioned replica.
                self.task = None
                await self.processor.enqueue(request, prepend=True)
                event(
                    logger,
                    f"Replica {self.model_key}[{self.replica_id}] evicted "
                    f"({type(e).__name__}) — re-queueing request, dropping from pool.",
                    level=logging.WARNING,
                    model_key=self.model_key,
                    replica_id=self.replica_id,
                    request_id=request.id,
                    api_key=request.api_key,
                    email=request.email,
                    stage="running",
                    error_type=f"evicted:{error_type_name(e)}",
                    exec_ms=elapsed_ms(self.current_started_at),
                )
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
                model_key=self.model_key,
                replica_id=self.replica_id,
                request_id=request.id,
                api_key=request.api_key,
                email=request.email,
                stage="running",
                error_type=error_type_name(e),
                exec_ms=elapsed_ms(self.current_started_at),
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
                await self.wait()
                event(
                    logger,
                    f"Replica {self.model_key}[{self.replica_id}] restarted "
                    f"and ready.",
                    level=logging.WARNING,
                    model_key=self.model_key,
                    replica_id=self.replica_id,
                    stage="restart",
                    event_type="replica_restarted",
                    exec_ms=elapsed_ms(restart_started),
                )

        finally:
            self.current_request = None
            self.current_started_at = None

    async def cancel(self, message: Optional[str] = None) -> None:
        """Cancel the worker task, erroring any in-flight request.

        Idempotent. The worker's ``finally`` runs even under cancellation, so
        the Processor still sees this replica drop itself. If a request is in
        flight, error it here — a teardown only notifies *queued* requests via
        ``Processor.reply``; the running one would otherwise hang. Only the
        dispatch is cancelled: a live actor runs the block to completion.
        """
        request = self.current_request
        if request is not None:
            await request.arespond(
                Status.ERROR,
                message
                or "Replica was evicted while processing your request. "
                "Sorry for the inconvenience. Please try again later.",
            )

        if self.task is not None and not self.task.done():
            self.task.cancel()

    async def kill(self, message: str) -> None:
        """Stop the in-flight request on the actor (``ndif kill``).

        Errors the request to its user, then asks the actor to stop it. The
        worker is left alone, so the replica stays in the pool. The actor
        ignores a cancel that reaches it before the block has begun, so the
        cancel is repeated until the dispatch returns. If the actor has not
        stopped the request after a few seconds this stops asking, and the
        replica takes its next request whenever the actor does return.
        """
        request = self.current_request
        if request is None:
            return
        await request.arespond(Status.ERROR, message)

        # The caller matched current_request a moment ago, so the actor's
        # in-flight request is overwhelmingly this one; the race we accept is
        # that it finished in between and the next one is cancelled.
        for _ in range(50):
            if self.current_request is not request:
                return
            try:
                handle = model_handle(self.model_key, self.replica_id)
                await asyncio.wait_for(handle.cancel.remote(), 5)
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
