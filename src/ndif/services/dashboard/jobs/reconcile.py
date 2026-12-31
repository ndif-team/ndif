#!/usr/bin/env python3
"""Reconcile the schedule store against the controller.

A push-based cron job that owns the schedule diff itself:

    1. Read ``schedule.json``.
    2. Filter to events whose ``[start, end)`` window contains "now". An
       event with ``end is None`` is open-ended ("active forever after start").
    3. Diff against (a) the previously-pushed model_keys persisted in
       ``.reconcile.state.json`` and (b) what the controller has HOT now.
       - to_evict   = previously-active − new-active
       - to_deploy  = new-active − currently-HOT (covers both "newly added"
         and "drifted out — controller no longer has it")
    4. Issue explicit evict / deploy CLI-lib calls. The controller no longer
       has any "sync mode" of its own; pinned just means "do not evict".
    5. Persist the new active set + per-event status back. Discord-notify
       failures.

Identity is the nnsight ``model_key`` — schedule entries get one stamped on
write (see ``routers/schedule.py::_canonicalize``) and so do controller
deployments via ``/status``. Comparison is exact-string.

Schedule entries always carry ``pinned=True`` (the schedule's whole purpose
is to keep models up).

Invoked from cron as::

    python -m ndif.services.dashboard.jobs.reconcile
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import json
import logging
import sys
from pathlib import Path
from typing import Optional

from ..backend.config import get_settings
from ..backend.schedule_store import ScheduleEvent, ScheduleStore, filter_active
from .util import get_mention, load_config, send_discord, summarize_error


logger = logging.getLogger("ndif.dashboard.reconcile")
logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(message)s")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _spec_from_event(e: ScheduleEvent) -> dict:
    return {
        "checkpoint": e.checkpoint,
        "revision": e.revision,
        "task": e.task,
        "trust_remote_code": e.trust_remote_code,  # part of the key the entry pins
        "pinned": True,  # schedule entries are always pinned
        "actor_class": e.actor_class,
        "envoy_class": e.envoy_class,
        "padding_factor": e.padding_factor,
        "execution_timeout_seconds": e.execution_timeout_seconds,
    }


def _load_state(state_path: Path) -> dict:
    if not state_path.exists():
        return {}
    try:
        return json.loads(state_path.read_text())
    except json.JSONDecodeError:
        return {}


def _save_state(state_path: Path, state: dict) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2))


def _fetch_hot_model_keys() -> Optional[set[str]]:
    """Return model_keys already satisfied by a pinned HOT or DEPLOYING replica.

    Reads live from the controller via Ray rather than the API service's
    Redis-cached ``/status`` (TTL ``NDIF_STATUS_TTL_S``, 60s). Unpinned
    replicas are excluded because LRU can still evict them, while early
    Ray-only ``DEPLOYING`` entries (before placement metadata is merged) are
    included so back-to-back passes do not stack duplicate replicas. Returns
    ``None`` on Ray-side error so callers skip the pass unless ``--force``.
    """
    from ..backend import ndif_client

    try:
        data = ndif_client.status()
    except Exception as e:
        logger.warning("Cannot read controller status: %s", e)
        return None

    deps = data.get("deployments") or {}
    satisfied: set[str] = set()
    for app_name, v in deps.items():
        # Unpinned replicas remain evictable by LRU, so they do not satisfy a
        # pinned schedule entry. Early Ray-only DEPLOYING entries omit ``pinned``
        # until the controller merges placement metadata; treat those as
        # satisfied so back-to-back passes do not stack duplicate replicas.
        if v.get("pinned") is False:
            continue
        level = v.get("deployment_level")
        if level == "HOT" or (
            level is None and v.get("application_state") == "DEPLOYING"
        ):
            mk = v.get("model_key")
            if not mk and ":ModelActor:" in app_name:
                mk = app_name.split(":ModelActor:", 1)[1]
            elif not mk and app_name.startswith("ModelActor:"):
                mk = app_name[len("ModelActor:"):]
            if mk:
                satisfied.add(mk)
    return satisfied


def _notify_failures(failed: list[dict]) -> None:
    if not failed:
        return
    settings = get_settings()
    config = load_config(settings.monitor_config_path)
    webhook = config.get("discord_webhook")
    if not webhook:
        return

    template = (
        config.get("messages", {}).get("schedule_failed")
        or "⚠️ **Scheduled deployment failed** {mention}\n{model_list}"
    )
    lines = [
        f"> **{f['checkpoint']}** — `{f['status']}`: {summarize_error(f.get('error'))}"
        for f in failed
    ]
    send_discord(webhook, template.format(
        mention=get_mention(config),
        model_list="\n".join(lines),
    ))


def _persist_state(
    state_path: Path,
    *,
    model_keys: list[str],
    active_count: int,
) -> None:
    _save_state(state_path, {
        "prev_model_keys": model_keys,
        "active_count": active_count,
        "last_run": dt.datetime.now(dt.timezone.utc).isoformat(),
    })


@contextlib.contextmanager
def _reconcile_lock(state_path: Path):
    """Serialize concurrent reconciles via flock on a sidecar lockfile.

    Multiple FastAPI ``BackgroundTasks`` (one per schedule write) and the
    every-2-min cron can otherwise interleave: each reads stale state,
    computes its diff against it, and the last save wins — leaking models
    or losing evictions. A blocking exclusive lock around the whole
    read-diff-act-write sequence makes them serialize cleanly. A pass lasts
    as long as the deploy/evict it runs: typically <30s, but unbounded on a
    dead Ray client, so the cron entry ``start.sh`` writes skips a tick that
    finds a run in progress and bounds each run with ``timeout``.
    """
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = state_path.with_suffix(state_path.suffix + ".lock")
    with open(lock_path, "a+") as fp:
        fcntl.flock(fp, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fp, fcntl.LOCK_UN)


# ---------------------------------------------------------------------------
# main entry
# ---------------------------------------------------------------------------


def reconcile_once(*, force: bool = False) -> dict:
    """Run one reconcile pass. Used by cron and by the FastAPI background
    task that fires after a schedule write.

    Args:
        force: If True, treat every active entry as needing a re-deploy and
            every disappeared entry as needing eviction, even if the
            persisted state and controller agree.

    Returns:
        ``{"changed": bool, "active": [...], "evicted": [...], "deployed": [...]}``
    """
    settings = get_settings()
    with _reconcile_lock(settings.reconcile_state_path):
        return _reconcile_locked(settings, force=force)


def _reconcile_locked(settings, *, force: bool) -> dict:
    store = ScheduleStore(settings.schedule_path)

    events = store.list()
    active = filter_active(events)
    new_keys: dict[str, ScheduleEvent] = {e.model_key: e for e in active}

    state = _load_state(settings.reconcile_state_path)
    prev_keys: set[str] = set(state.get("prev_model_keys") or [])

    # to_evict: was-pinned, not-anymore
    to_evict = sorted(prev_keys - set(new_keys))

    # to_deploy: newly added OR drifted out of the controller's HOT set.
    hot_keys = _fetch_hot_model_keys()
    new_keys_list = list(new_keys.keys())
    active_count = len(active)
    active_names = [e.checkpoint for e in active]

    # If we couldn't read controller state, skip this tick and let the next
    # cron run retry. Acting blind would stack pinned replicas: every active
    # scheduled model would look like it had drifted out of HOT and get an
    # additive pinned deploy on top of the one already serving. ``force``
    # still bypasses since it's a deliberate operator override.
    if hot_keys is None and not force:
        logger.warning(
            "Skipping reconcile: controller status unavailable; will retry next tick"
        )
        return {
            "changed": False, "active": active_names,
            "evicted": [], "deployed": [],
            "skipped": "controller_status_unavailable",
        }

    if force:
        to_deploy_events = list(new_keys.values())
    else:
        to_deploy_events = [
            ev for mk, ev in new_keys.items()
            if mk not in hot_keys
        ]

    if not to_evict and not to_deploy_events:
        logger.info("No change (%d active event(s)); controller in sync", active_count)
        _persist_state(settings.reconcile_state_path,
                       model_keys=new_keys_list, active_count=active_count)
        return {"changed": False, "active": active_names, "evicted": [], "deployed": []}

    logger.info(
        "Reconciling: evict=%d deploy=%d (active=%d)",
        len(to_evict), len(to_deploy_events), active_count,
    )

    # Lazy import — keeps the FastAPI startup cost low.
    from ..backend import ndif_client

    evicted: list[str] = []
    failed: list[dict] = []

    # ---- Evict removed entries -----------------------------------------
    if to_evict:
        try:
            r = ndif_client.evict(model_keys=to_evict)
        except Exception as e:
            level = "error" if isinstance(e, ndif_client.NDIFConnectivityError) else "exception"
            getattr(logger, level)("Evict step failed: %s", e)
            return {
                "changed": False, "active": active_names,
                "evicted": [], "deployed": [], "error": str(e),
            }
        for line in r.get("logs", []):
            logger.info("[evict] %s", line)
        for entry in r.get("results", []):
            logger.info(
                "[evict-result] %s status=%s",
                entry.get("model_key"), entry.get("status"),
            )
        evicted = list(to_evict)

    # ---- Deploy added / drifted entries --------------------------------
    deploy_result: dict = {}
    deploy_specs: list[dict] = []
    if to_deploy_events:
        deploy_specs = [_spec_from_event(e) for e in to_deploy_events]
        try:
            deploy_result = ndif_client.deploy(deploy_specs, sync=False)
        except Exception as e:
            level = "error" if isinstance(e, ndif_client.NDIFConnectivityError) else "exception"
            getattr(logger, level)("Deploy step failed: %s", e)
            # Eviction already happened — persist so we don't try to evict
            # the same models again next tick.
            _persist_state(settings.reconcile_state_path,
                           model_keys=new_keys_list, active_count=active_count)
            return {
                "changed": True, "active": active_names,
                "evicted": evicted, "deployed": [], "error": str(e),
            }
        for line in deploy_result.get("logs", []):
            logger.info("[deploy] %s", line)
        for d in deploy_result.get("deployments", []):
            logger.info(
                "[deploy-result] %s status=%s%s",
                d.get("checkpoint"), d.get("status"),
                f" error={d['error']}" if d.get("error") else "",
            )

    # Update per-event status from the deploy result, then notify. Keyed by
    # model_key, not checkpoint: two entries for one checkpoint under
    # different tasks are different deployments and must not swap statuses.
    by_key = {
        d.get("model_key"): d for d in deploy_result.get("deployments", [])
    }
    for ev in active:
        d = by_key.get(ev.model_key)
        if d is None:
            continue
        store.mark_status(ev.id, d["status"], d.get("error"))
        if d.get("error"):
            failed.append({
                "checkpoint": ev.checkpoint,
                "status": d["status"],
                "error": d["error"],
            })

    _persist_state(settings.reconcile_state_path,
                   model_keys=new_keys_list, active_count=active_count)
    _notify_failures(failed)

    # Mirror successful schedule-driven deploys into the autocomplete cache,
    # same as ad-hoc deploys do via the deployments router.
    if deploy_specs:
        from ..backend import cache_store
        cache_store.add_from_deploy_result(
            settings.cache_path, deploy_specs, deploy_result.get("deployments") or [],
        )

    deployed = [e.model_key for e in to_deploy_events]
    return {"changed": True, "active": active_names, "evicted": evicted, "deployed": deployed}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--force", action="store_true",
        help="Re-push every active entry, even if state agrees",
    )
    args = parser.parse_args()

    out = reconcile_once(force=args.force)
    print(json.dumps(out, default=str))
    if out.get("error"):
        sys.exit(1)


if __name__ == "__main__":
    main()
