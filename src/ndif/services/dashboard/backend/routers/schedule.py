"""Schedule CRUD.

Every write schedules a debounced, single-flight reconcile so the user sees
their change take effect without waiting for the next cron tick and a burst of
rapid edits runs one reconcile pass instead of N.
"""

from __future__ import annotations

import logging
import threading

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status

from ..auth import require_auth
from ..config import Settings, get_settings
from ..schedule_store import ScheduleEvent, ScheduleEventIn, ScheduleStore


def _canonicalize(payload: ScheduleEventIn) -> ScheduleEventIn:
    """Resolve user input via HF and stamp canonical fields onto the payload.

    Lazy-imports nnsight via ``cli/lib/util.canonicalize_checkpoint``; first
    call may take ~1-2s. Surfaces lookup failures as HTTP 400 so a typo'd
    repo gets caught at write time instead of silently failing on the next
    reconcile tick. Persisting the ``model_key`` here means everything
    downstream — reconcile diff, /api/status pinned tag, evict — can use
    exact-string ``model_key`` comparison.
    """
    from .....cli.lib.models import canonicalize_checkpoint

    try:
        canon_cp, canon_rev, model_key = canonicalize_checkpoint(
            payload.checkpoint, payload.revision, payload.envoy_class, payload.task,
            payload.trust_remote_code,
        )
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"Could not resolve {payload.checkpoint!r} on HuggingFace: {e}",
        )
    return payload.model_copy(update={
        "checkpoint": canon_cp,
        "revision": canon_rev,
        "model_key": model_key,
    })


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/schedule", tags=["schedule"])


def _store(settings: Settings = Depends(get_settings)) -> ScheduleStore:
    return ScheduleStore(settings.schedule_path)


_reconcile_lock = threading.Lock()
_reconcile_timer: threading.Timer | None = None
_reconcile_generation = 0
_reconcile_running = False
_reconcile_pending = False
_reconcile_delay = 0.0


def _trigger_reconcile() -> None:
    """Best-effort: kick the reconcile job after a write.

    Imported lazily so backend startup doesn't pay the cost of importing
    ``ray`` / ``nnsight`` until a write actually happens.
    """
    try:
        from ...jobs.reconcile import reconcile_once
        reconcile_once()
    except Exception:
        logger.exception("Background reconcile failed; the next cron tick will retry")


def _arm_timer_locked(delay_seconds: float) -> None:
    global _reconcile_timer, _reconcile_generation
    _reconcile_generation += 1
    gen = _reconcile_generation
    if _reconcile_timer is not None:
        _reconcile_timer.cancel()
    timer = threading.Timer(delay_seconds, _run_coalesced_reconcile, args=(gen,))
    timer.daemon = True
    _reconcile_timer = timer
    timer.start()


def _run_coalesced_reconcile(generation: int) -> None:
    """Run one reconcile pass, re-arming a single trailing pass if writes arrive mid-run."""
    global _reconcile_timer, _reconcile_running, _reconcile_pending
    with _reconcile_lock:
        if generation != _reconcile_generation:
            return
        _reconcile_timer = None
        if _reconcile_running:
            _reconcile_pending = True
            return
        _reconcile_running = True
        _reconcile_pending = False

    try:
        _trigger_reconcile()
    finally:
        with _reconcile_lock:
            _reconcile_running = False
            if _reconcile_pending:
                _reconcile_pending = False
                _arm_timer_locked(_reconcile_delay)


def _schedule_reconcile(delay_seconds: float | None = None) -> None:
    """Debounce and serialize schedule-triggered reconciles.

    A burst of rapid POST/PUT/DELETE edits resets a single timer so only one
    reconcile runs after edits settle. Writes arriving while a pass is already
    in flight mark a pending flag so a single debounced trailing pass runs
    afterward instead of stacking concurrent passes.
    """
    global _reconcile_pending, _reconcile_delay
    if delay_seconds is None:
        delay_seconds = get_settings().reconcile_debounce_seconds
    with _reconcile_lock:
        _reconcile_delay = delay_seconds
        if _reconcile_running:
            _reconcile_pending = True
            return
        _arm_timer_locked(delay_seconds)


@router.get("", response_model=list[ScheduleEvent])
def list_events(_: str = Depends(require_auth), store: ScheduleStore = Depends(_store)):
    return store.list()


@router.post("", response_model=ScheduleEvent, status_code=status.HTTP_201_CREATED)
def create_event(
    payload: ScheduleEventIn,
    background: BackgroundTasks,
    _: str = Depends(require_auth),
    settings: Settings = Depends(get_settings),
    store: ScheduleStore = Depends(_store),
):
    event = store.create(_canonicalize(payload))
    background.add_task(_schedule_reconcile, settings.reconcile_debounce_seconds)
    return event


@router.get("/{event_id}", response_model=ScheduleEvent)
def get_event(
    event_id: str,
    _: str = Depends(require_auth),
    store: ScheduleStore = Depends(_store),
):
    event = store.get(event_id)
    if event is None:
        raise HTTPException(status_code=404, detail="Event not found")
    return event


@router.put("/{event_id}", response_model=ScheduleEvent)
def update_event(
    event_id: str,
    payload: ScheduleEventIn,
    background: BackgroundTasks,
    _: str = Depends(require_auth),
    settings: Settings = Depends(get_settings),
    store: ScheduleStore = Depends(_store),
):
    event = store.update(event_id, _canonicalize(payload))
    if event is None:
        raise HTTPException(status_code=404, detail="Event not found")
    background.add_task(_schedule_reconcile, settings.reconcile_debounce_seconds)
    return event


@router.delete("/{event_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_event(
    event_id: str,
    background: BackgroundTasks,
    _: str = Depends(require_auth),
    settings: Settings = Depends(get_settings),
    store: ScheduleStore = Depends(_store),
):
    if not store.delete(event_id):
        raise HTTPException(status_code=404, detail="Event not found")
    background.add_task(_schedule_reconcile, settings.reconcile_debounce_seconds)
