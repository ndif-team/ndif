import logging
import math
import time
import uuid
from dataclasses import dataclass
from enum import IntEnum
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from ......common.types import MODEL_KEY, NODE_ID, REPLICA_ID
from .deployment import Deployment, DeploymentLevel
from .evaluator import tp_degree

logger = logging.getLogger("ndif.controller")


def _new_replica_id() -> REPLICA_ID:
    return uuid.uuid4().hex[:5]


class CandidateLevel(IntEnum):
    """How attractive a node is for placing a replica (lower = better)."""

    DEPLOYED = 0
    CACHED_AND_FREE = 1
    FREE = 2
    CACHED_AND_FULL = 3
    FULL = 4
    CANT_ACCOMMODATE = 5


class Candidate:
    def __init__(
        self,
        candidate_level: CandidateLevel,
        gpus: Optional[Dict[int, int]] = None,
        evictions: Optional[List[Tuple[MODEL_KEY, REPLICA_ID]]] = None,
        reason: Optional[str] = None,
    ):
        self.candidate_level = candidate_level
        # Why this node can't take the replica, when that isn't "no room" —
        # a request for a GPU count the model cannot split into, say. Surfaced
        # to whoever asked, because the default message ("the cluster ran out of
        # room") sends them looking at the wrong thing entirely.
        self.reason = reason
        self.gpus = gpus if gpus else {}
        self.evictions: List[Tuple[MODEL_KEY, REPLICA_ID]] = (
            evictions if evictions else []
        )


@dataclass
class GPU:
    index: int
    memory_bytes: int
    available_memory_bytes: int = None

    def __post_init__(self):
        if self.available_memory_bytes is None:
            self.available_memory_bytes = self.memory_bytes

    def fits(self, model_size_bytes: int) -> bool:
        return self.available_memory_bytes >= model_size_bytes


@dataclass
class GPUResources:
    gpu_type: str
    gpus: list[GPU]
    # What a replica's CUDA context takes on a card, beside its allocation.
    context_bytes: int = 0

    @property
    def total(self) -> int:
        return len(self.gpus)

    @property
    def memory_bytes(self) -> int:
        return self.gpus[0].memory_bytes if self.gpus else 0

    def required(self, model_size_in_bytes: int) -> int:
        if self.memory_bytes == 0:
            raise ValueError("GPU memory bytes is 0")
        return math.ceil(
            model_size_in_bytes / (self.memory_bytes - self.context_bytes)
        )

    def fitting(self, model_size_bytes: int) -> list[GPU]:
        """GPUs that can fit the model and its context, least-available-memory
        first (best-fit)."""
        return sorted(
            [
                gpu
                for gpu in self.gpus
                if gpu.fits(model_size_bytes + self.context_bytes)
            ],
            key=lambda g: g.available_memory_bytes,
        )

    def allocate(self, allocation: dict[int, int]) -> None:
        """Deduct GPU memory for a pre-computed allocation (gpu_index -> bytes)."""
        gpu_map = {gpu.index: gpu for gpu in self.gpus}
        for idx, bytes_allocated in allocation.items():
            gpu_map[idx].available_memory_bytes -= bytes_allocated

    def release(self, allocation: dict[int, int]) -> None:
        """Release GPU memory from a previous allocation (gpu_index -> bytes)."""
        gpu_map = {gpu.index: gpu for gpu in self.gpus}
        for idx, bytes_allocated in allocation.items():
            gpu_map[idx].available_memory_bytes += bytes_allocated


@dataclass
class CPUResources:
    memory_bytes: int
    available_memory_bytes: int

    def allocate(self, size_bytes: int) -> None:
        self.available_memory_bytes -= size_bytes

    def release(self, size_bytes: int) -> None:
        self.available_memory_bytes += size_bytes


class Node:
    """A GPU node: its resources, its HOT deployments, and its WARM cache."""

    def __init__(
        self,
        id: NODE_ID,
        name: str,
        gpu_resources: GPUResources,
        cpu_resources: CPUResources,
        minimum_deployment_time_seconds: float = None,
    ):
        self.id = id
        self.name = name
        self.gpu_resources = gpu_resources
        self.cpu_resources = cpu_resources
        self.minimum_deployment_time_seconds = minimum_deployment_time_seconds

        self.deployments: Dict[MODEL_KEY, Dict[REPLICA_ID, Deployment]] = {}
        self.cache: Dict[MODEL_KEY, Dict[REPLICA_ID, Deployment]] = {}

    def iter_deployments(self):
        """Yield (model_key, replica_id, Deployment) for every HOT replica."""
        for model_key, replicas in self.deployments.items():
            for replica_id, deployment in replicas.items():
                yield model_key, replica_id, deployment

    def iter_cache(self):
        """Yield (model_key, replica_id, Deployment) for every WARM replica."""
        for model_key, replicas in self.cache.items():
            for replica_id, deployment in replicas.items():
                yield model_key, replica_id, deployment

    def get_state(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "resources": {
                "gpu_type": self.gpu_resources.gpu_type,
                "total_gpus": self.gpu_resources.total,
                "gpu_memory_bytes": self.gpu_resources.memory_bytes,
                "cpu_memory_bytes": self.cpu_resources.memory_bytes,
                "available_cpu_memory_bytes": self.cpu_resources.available_memory_bytes,
                "gpu_details": [
                    {
                        "index": gpu.index,
                        "memory_bytes": gpu.memory_bytes,
                        "available_memory_bytes": gpu.available_memory_bytes,
                    }
                    for gpu in self.gpu_resources.gpus
                ],
            },
            "deployments": [
                deployment.get_state()
                for _, _, deployment in self.iter_deployments()
            ],
            "num_deployments": sum(
                len(replicas) for replicas in self.deployments.values()
            ),
            "cache": [
                deployment.get_state() for _, _, deployment in self.iter_cache()
            ],
            "cache_size": sum(
                deployment.size_bytes for _, _, deployment in self.iter_cache()
            ),
        }

    def deploy(
        self,
        model_key: MODEL_KEY,
        candidate: Candidate,
        size_bytes: int,
        pinned: Optional[bool] = None,
        exclude: Optional[Set[MODEL_KEY]] = None,
        execution_timeout_seconds: Optional[float] = None,
        actor_class: Optional[Union[str, type]] = None,
        dtype: Optional[str] = None,
    ) -> REPLICA_ID:
        """Place a new HOT replica, optionally promoting a WARM one.

        Returns the new replica_id (reused from the WARM replica when promoting
        from cache, freshly generated otherwise).
        """
        # Evict the GPU models needed to make room for the new one.
        for eviction_model_key, eviction_replica_id in candidate.evictions:
            self.evict(eviction_model_key, eviction_replica_id, exclude=exclude)

        self.gpu_resources.allocate(candidate.gpus)

        # WARM->HOT promotion reuses the cached replica_id so the actor name
        # stays stable across the transition.
        # A process keeps its CUDA context on every card it has served from.
        contexts = dict.fromkeys(candidate.gpus, self.gpu_resources.context_bytes)
        if self.cache.get(model_key):
            replica_id = next(iter(self.cache[model_key]))
            contexts |= self.remove(model_key, replica_id).contexts
        else:
            replica_id = _new_replica_id()
        self.gpu_resources.allocate(contexts)

        # A parked replica is dropped when a card needs its context's room.
        for gpu in self.gpu_resources.gpus:
            for parked_key, parked_id, parked in list(self.iter_cache()):
                if gpu.available_memory_bytes >= 0:
                    break
                if gpu.index in parked.contexts:
                    self.evict(parked_key, parked_id)

        self.deployments.setdefault(model_key, {})[replica_id] = Deployment(
            model_key=model_key,
            replica_id=replica_id,
            deployment_level=DeploymentLevel.HOT,
            gpus=candidate.gpus,
            size_bytes=size_bytes,
            pinned=pinned,
            node_id=self.id,
            execution_timeout_seconds=execution_timeout_seconds,
            actor_class=actor_class,
            dtype=dtype,
            contexts=contexts,
        )

        return replica_id

    def remove(
        self, model_key: MODEL_KEY, replica_id: REPLICA_ID
    ) -> Optional[Deployment]:
        """Drop a replica, HOT or WARM, and release everything booked for it."""
        for level in (self.deployments, self.cache):
            if replica_id not in level.get(model_key, {}):
                continue
            deployment = level[model_key].pop(replica_id)
            if not level[model_key]:
                del level[model_key]
            if level is self.cache:
                self.cpu_resources.release(deployment.size_bytes)
            self.gpu_resources.release(deployment.gpus)
            self.gpu_resources.release(deployment.contexts)
            return deployment

    def find_cache_evictions(
        self, size_bytes: int, exclude: Optional[Set[MODEL_KEY]] = None
    ) -> Optional[List[Deployment]]:
        """Smallest set of cached deployments to evict to free ``size_bytes`` of CPU.

        Greedily selects cached deployments by size ascending. Returns the list,
        or ``None`` if not enough can be freed.
        """
        needed = size_bytes - self.cpu_resources.available_memory_bytes
        if needed <= 0:
            return []

        evictions = []
        cached_replicas = [dep for _, _, dep in self.iter_cache()]
        for deployment in sorted(cached_replicas, key=lambda x: x.size_bytes):
            if exclude is not None and deployment.model_key in exclude:
                continue
            evictions.append(deployment)
            needed -= deployment.size_bytes
            if needed <= 0:
                return evictions

        return None

    def evict(
        self,
        model_key: MODEL_KEY,
        replica_id: REPLICA_ID,
        exclude: Optional[Set[MODEL_KEY]] = None,
    ):
        """Evict a specific replica from this node.

        WARM replicas are dropped immediately. HOT replicas release their GPU
        memory and, if there's (or can be made) CPU room, demote to WARM
        (preserving replica_id); otherwise they are removed outright.
        """
        if replica_id in self.cache.get(model_key, {}):
            cached = self.remove(model_key, replica_id)
            logger.info(
                f"Evicting WARM {model_key}[{replica_id}] from {self.name}, "
                f"freed {cached.size_bytes} bytes"
            )
            return

        deployment = self.remove(model_key, replica_id)

        # A replica whose actor cannot be parked is removed outright: there is
        # no point freeing CPU room for weights that will never move there, and
        # demoting it would leave the controller believing a WARM replica exists
        # while the actor still holds its GPUs.
        cache_evictions = (
            self.find_cache_evictions(deployment.size_bytes, exclude=exclude)
            if deployment.cacheable
            else None
        )

        if cache_evictions is not None:
            for eviction_deployment in cache_evictions:
                logger.info(
                    f"Evicting {eviction_deployment.model_key}"
                    f"[{eviction_deployment.replica_id}] from cache to make room "
                    f"for {model_key}[{replica_id}]"
                )
                self.remove(
                    eviction_deployment.model_key, eviction_deployment.replica_id
                )

            self.cpu_resources.allocate(deployment.size_bytes)
            self.gpu_resources.allocate(deployment.contexts)

            self.cache.setdefault(model_key, {})[replica_id] = Deployment(
                model_key=deployment.model_key,
                replica_id=replica_id,
                deployment_level=DeploymentLevel.WARM,
                gpus={},
                size_bytes=deployment.size_bytes,
                pinned=False,
                node_id=self.id,
                actor_class=deployment.actor_class,
                dtype=deployment.dtype,
                contexts=deployment.contexts,
            )

    def evictable(self, deployment: Deployment, pinned: bool) -> bool:
        """Whether ``deployment`` may be evicted to place a (possibly pinned) model."""
        if deployment.pinned:
            return False
        if (
            not pinned
            and self.minimum_deployment_time_seconds is not None
            and time.time() - deployment.deployed
            < self.minimum_deployment_time_seconds
        ):
            return False
        return True

    def find_evictions(
        self,
        gpus_needed: int,
        per_gpu_bytes: int,
        pinned: bool = False,
        exclude: Optional[Set[MODEL_KEY]] = None,
    ) -> tuple[List[Tuple[MODEL_KEY, REPLICA_ID]], Dict[int, int]]:
        """Cheapest evictions to make ``gpus_needed`` GPUs each have ``per_gpu_bytes``.

        Single- and multi-GPU are handled uniformly: a fractional model is
        gpus_needed=1 / per_gpu_bytes=model_size; a multi-GPU model is
        gpus_needed=N / per_gpu_bytes=full_gpu_memory. Each (model_key,
        replica_id) is an independent evictable unit.

        Returns ``(evictions, gpus)``; ``([], {})`` if the node can't fit it.
        """
        occupants_by_gpu: Dict[int, List[tuple]] = {
            gpu.index: [] for gpu in self.gpu_resources.gpus
        }
        for mk, replicas in self.deployments.items():
            if exclude is not None and mk in exclude:
                continue
            for rid, dep in replicas.items():
                if not self.evictable(dep, pinned):
                    continue
                for gpu_idx, alloc_bytes in dep.gpus.items():
                    occupants_by_gpu[gpu_idx].append(
                        (mk, rid, alloc_bytes + self.gpu_resources.context_bytes)
                    )

        gpu_plans: List[Tuple[int, List[Tuple[MODEL_KEY, REPLICA_ID]]]] = []
        for gpu in self.gpu_resources.gpus:
            # A parked replica's context is room: placing drops it if need be.
            parked = sum(
                dep.contexts.get(gpu.index, 0) for _, _, dep in self.iter_cache()
            )
            needed = (
                per_gpu_bytes
                + self.gpu_resources.context_bytes
                - gpu.available_memory_bytes
                - parked
            )
            if needed <= 0:
                gpu_plans.append((gpu.index, []))
                continue

            occupants = sorted(occupants_by_gpu[gpu.index], key=lambda x: x[2])
            freed = 0
            eviction_keys: List[Tuple[MODEL_KEY, REPLICA_ID]] = []
            for mk, rid, alloc_bytes in occupants:
                eviction_keys.append((mk, rid))
                freed += alloc_bytes
                if freed >= needed:
                    break

            if freed >= needed:
                gpu_plans.append((gpu.index, eviction_keys))

        if len(gpu_plans) < gpus_needed:
            return [], {}

        gpu_plans.sort(key=lambda x: len(x[1]))

        all_evictions: set[Tuple[MODEL_KEY, REPLICA_ID]] = set()
        gpus: Dict[int, int] = {}
        for gpu_index, eviction_keys in gpu_plans[:gpus_needed]:
            all_evictions.update(eviction_keys)
            gpus[gpu_index] = per_gpu_bytes

        return list(all_evictions), gpus

    def evaluate(
        self,
        model_key: MODEL_KEY,
        model_size_in_bytes: int,
        pinned: bool = False,
        exclude: Optional[Set[MODEL_KEY]] = None,
        max_tp: Optional[int] = None,
        gpus: Optional[int] = None,
        per_gpu_bytes: Optional[int] = None,
    ) -> Candidate:
        cached = model_key in self.cache and bool(self.cache[model_key])

        if gpus is not None:
            # Asked for outright. Still has to be a count the model shards into:
            # transformers will not run an uneven split, so a request for three
            # cards on a model that halves is refused here rather than failing at
            # load, after the cards have been reserved and the weights read.
            if max_tp is not None and gpus > 1 and tp_degree(max_tp, gpus) != gpus:
                reason = (
                    f"asked for {gpus} GPUs, but this model shards at most "
                    f"{max_tp} ways and {gpus} is not one of those — "
                    "tensor parallelism needs an even split. Pick a divisor of "
                    f"{max_tp}, or set max_tp: 0 to spread it layer-by-layer "
                    "instead."
                )
                logger.error(f"=> {model_key} {reason}")
                return Candidate(
                    candidate_level=CandidateLevel.CANT_ACCOMMODATE, reason=reason
                )
            gpus_needed = gpus
        else:
            gpus_needed = self.gpu_resources.required(model_size_in_bytes)

            # A model that will be split across cards has to be split *evenly*,
            # so round the count up to a degree it actually shards into: one that
            # needs three cards and shards eight ways takes four. Fitting is what
            # matters here, not the extra card — an uneven split doesn't run.
            degree = tp_degree(max_tp, gpus_needed)
            if degree is not None and degree > gpus_needed:
                logger.debug(
                    f"=> {model_key} needs {gpus_needed} GPU(s) but shards into "
                    f"{degree}; asking for {degree}"
                )
                gpus_needed = degree

        if gpus_needed > self.gpu_resources.total:
            return Candidate(candidate_level=CandidateLevel.CANT_ACCOMMODATE)

        # Each card is charged its share, not all of it. A model spread over
        # several GPUs holds roughly ``size / n`` on each -- exactly that under
        # tensor parallelism, and near enough under accelerate, whose imbalance
        # is one layer's worth and already inside the padding this size carries.
        # Charging 100% of every card it touches (as this used to) made a
        # multi-GPU replica block cards it was barely using.
        # An even share unless told otherwise. Worth being able to say otherwise:
        # accelerate's split is only near-even, and a caller who knows what its
        # layers weigh can book the truth rather than the average.
        if per_gpu_bytes is None:
            per_gpu_bytes = math.ceil(model_size_in_bytes / gpus_needed)

        fitting_gpus = self.gpu_resources.fitting(per_gpu_bytes)

        if len(fitting_gpus) >= gpus_needed:
            gpus = {gpu.index: per_gpu_bytes for gpu in fitting_gpus[:gpus_needed]}
            return Candidate(
                candidate_level=(
                    CandidateLevel.CACHED_AND_FREE if cached else CandidateLevel.FREE
                ),
                gpus=gpus,
            )

        evictions, gpus = self.find_evictions(
            gpus_needed, per_gpu_bytes, pinned=pinned, exclude=exclude
        )
        if not gpus:
            return Candidate(candidate_level=CandidateLevel.CANT_ACCOMMODATE)

        return Candidate(
            candidate_level=(
                CandidateLevel.CACHED_AND_FULL if cached else CandidateLevel.FULL
            ),
            gpus=gpus,
            evictions=evictions,
        )

    def purge(self):
        for _, _, deployment in self.iter_deployments():
            deployment.delete()
        for _, _, cached in self.iter_cache():
            cached.delete()
