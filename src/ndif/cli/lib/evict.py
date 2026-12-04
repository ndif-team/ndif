"""Programmatic implementation of ``ndif evict`` (Ray controller only)."""

from __future__ import annotations

from typing import Optional

from .. import config
from ._common import NDIFConnectivityError, OnMessage, emit, ensure_ray_connected
from .dispatcher import reconcile
from .models import (
    extract_task_from_model_key,
    get_current_deployments,
    get_model_key,
)


def evict(
    *,
    checkpoints: Optional[list[tuple[str, Optional[str]]]] = None,
    task: Optional[str] = None,
    envoy_class: Optional[str] = None,
    trust_remote_code: bool = False,
    model_keys: Optional[list[str]] = None,
    evict_all: bool = False,
    replica: Optional[str] = None,
    ray_address: Optional[str] = None,
    on_message: OnMessage = None,
) -> dict:
    """Evict models from the cluster.

    Provide exactly one of: ``checkpoints``, ``model_keys``, ``evict_all=True``.
    By default every HOT and WARM replica of each target is evicted; pass
    ``replica=<id>`` with a single-model selector to target one.

    Returns ``{"results": [{"model_key", "status", "replicas": [...]}]}``.
    """
    import ray

    from ...common.providers.ray import get_controller_actor_handle

    modes = [bool(checkpoints), bool(model_keys), evict_all]
    if sum(modes) != 1:
        raise ValueError("Specify exactly one of: checkpoints, model_keys, evict_all")

    if replica is not None:
        if evict_all:
            raise ValueError("--replica cannot be combined with evict_all")
        if (checkpoints and len(checkpoints) > 1) or (model_keys and len(model_keys) > 1):
            raise ValueError("--replica targets a single replica — supply exactly one model")

    ray_address = ray_address or config.get("NDIF_RAY_ADDRESS")

    emit(on_message, f"Connecting to Ray at {ray_address}...")
    ensure_ray_connected(ray_address)
    controller = get_controller_actor_handle()

    if evict_all:
        target_keys = sorted({
            d["model_key"] for d in get_current_deployments(level="HOT") if "model_key" in d
        })
        if not target_keys:
            return {"results": []}
    elif checkpoints:
        target_keys = []
        for cp, rev in checkpoints:
            mk = get_model_key(cp, rev, envoy_class, task=task,
                               trust_remote_code=trust_remote_code)
            target_keys.append(mk)
            emit(on_message, f"  Model key for {cp}: {mk}")
            if task is None and extract_task_from_model_key(mk):
                emit(on_message,
                     f"  Task not given; inferred "
                     f"'{extract_task_from_model_key(mk)}' from the checkpoint")
    else:
        target_keys = list(model_keys or [])

    emit(on_message, f"Evicting from {len(target_keys)} model(s)...")

    out: list[dict] = []
    for mk in target_keys:
        response = ray.get(controller.evict.remote(mk, replica))
        replicas = response.replicas
        if not replicas:
            emit(on_message, f"  ✗ {mk}: nothing to evict")
            out.append({"model_key": mk, "status": "not_found", "replicas": []})
            continue

        emit(on_message, f"  ✓ {mk}: evicted {len(replicas)} replica(s)")
        records = []
        for r in replicas:
            freed_gpu_bytes = sum(r.gpus.values())
            freed_gbs = r.size_bytes / 1024 / 1024 / 1024
            emit(on_message, f"      - [{r.replica_id}] {len(r.gpus)} GPU(s), {round(freed_gbs, 4)} GB")
            records.append({
                "replica_id": r.replica_id,
                "freed_gpus": len(r.gpus),
                "freed_gpu_memory_bytes": freed_gpu_bytes,
                "freed_memory_gbs": freed_gbs,
            })
        out.append({"model_key": mk, "status": "evicted", "replicas": records})

    # Have the dispatcher refresh its replica pool for the evicted models.
    reconcile(target_keys)

    return {"results": out}


__all__ = ["evict", "NDIFConnectivityError"]
