"""Unit tests for debounced schedule reconciliation and in-flight deploy dedup."""

from __future__ import annotations

import datetime as dt
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ndif.services.dashboard.backend.routers import schedule as schedule_router
from ndif.services.dashboard.backend.schedule_store import ScheduleEventIn, ScheduleStore
from ndif.services.dashboard.jobs import reconcile as reconcile_job


@pytest.fixture(autouse=True)
def _reset_scheduler_state():
    with schedule_router._reconcile_lock:
        if schedule_router._reconcile_timer is not None:
            schedule_router._reconcile_timer.cancel()
            schedule_router._reconcile_timer = None
        schedule_router._reconcile_generation += 1
        schedule_router._reconcile_running = False
        schedule_router._reconcile_pending = False
        schedule_router._reconcile_delay = 0.0
    yield
    with schedule_router._reconcile_lock:
        if schedule_router._reconcile_timer is not None:
            schedule_router._reconcile_timer.cancel()
            schedule_router._reconcile_timer = None
        schedule_router._reconcile_generation += 1
        schedule_router._reconcile_running = False
        schedule_router._reconcile_pending = False


def test_schedule_reconcile_coalesces_burst_into_single_pass(monkeypatch):
    calls: list[float] = []
    done = threading.Event()

    def fake_trigger() -> None:
        calls.append(time.monotonic())
        done.set()

    monkeypatch.setattr(schedule_router, "_trigger_reconcile", fake_trigger)

    for _ in range(6):
        schedule_router._schedule_reconcile(delay_seconds=0.12)
        time.sleep(0.015)

    assert done.wait(timeout=2.0)
    time.sleep(0.25)
    assert len(calls) == 1


def test_schedule_reconcile_serializes_mid_flight_writes_into_one_trailing_pass(monkeypatch):
    started_first = threading.Event()
    release_first = threading.Event()
    finished_second = threading.Event()
    active = 0
    max_concurrent = 0
    runs = 0
    lock = threading.Lock()

    def fake_trigger() -> None:
        nonlocal active, max_concurrent, runs
        with lock:
            active += 1
            max_concurrent = max(max_concurrent, active)
            runs += 1
            run_num = runs
        try:
            if run_num == 1:
                started_first.set()
                release_first.wait(timeout=2.0)
            else:
                finished_second.set()
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(schedule_router, "_trigger_reconcile", fake_trigger)

    schedule_router._schedule_reconcile(delay_seconds=0.05)
    assert started_first.wait(timeout=2.0)

    # Burst of edits arriving while pass 1 is in flight should coalesce into one trailing pass.
    for _ in range(4):
        schedule_router._schedule_reconcile(delay_seconds=0.05)
    release_first.set()

    assert finished_second.wait(timeout=2.0)
    time.sleep(0.2)
    assert max_concurrent == 1
    assert runs == 2


def test_fetch_hot_model_keys_classifies_pinned_deploying_and_unpinned(monkeypatch):
    from ndif.services.dashboard.backend import ndif_client

    fake_status = {
        "deployments": {
            "r0:ModelActor:mk_pinned_hot": {
                "deployment_level": "HOT",
                "application_state": "RUNNING",
                "pinned": True,
                "model_key": "mk_pinned_hot",
            },
            "r0:ModelActor:mk_unpinned_hot": {
                "deployment_level": "HOT",
                "application_state": "RUNNING",
                "pinned": False,
                "model_key": "mk_unpinned_hot",
            },
            "r0:ModelActor:mk_pinned_loading": {
                "deployment_level": "HOT",
                "application_state": "DEPLOYING",
                "pinned": True,
                "model_key": "mk_pinned_loading",
            },
            "r1:ModelActor:mk_ray_only_deploying": {
                "application_state": "DEPLOYING",
            },
            "ModelActor:mk_ray_prefix_deploying": {
                "application_state": "DEPLOYING",
            },
            "r0:ModelActor:mk_warm": {
                "deployment_level": "WARM",
                "model_key": "mk_warm",
            },
            "org/cold": {
                "deployment_level": "COLD",
                "repo_id": "org/cold",
            },
        }
    }
    monkeypatch.setattr(ndif_client, "status", lambda: fake_status)

    keys = reconcile_job._fetch_hot_model_keys()
    assert keys == {
        "mk_pinned_hot",
        "mk_pinned_loading",
        "mk_ray_only_deploying",
        "mk_ray_prefix_deploying",
    }


def test_reconcile_skips_already_pinned_or_deploying_and_pins_unpinned(
    tmp_path: Path, monkeypatch
):
    from ndif.services.dashboard.backend import ndif_client

    schedule_path = tmp_path / "schedule.json"
    state_path = tmp_path / ".reconcile.state.json"
    cache_path = tmp_path / "cache.json"
    store = ScheduleStore(schedule_path)
    now = dt.datetime.now(dt.timezone.utc)
    start = now - dt.timedelta(hours=1)
    end = now + dt.timedelta(hours=1)

    for ckpt, mk in [
        ("org/already-pinned", "mk_already_pinned"),
        ("org/in-flight", "mk_in_flight"),
        ("org/unpinned-hot", "mk_unpinned_hot"),
    ]:
        ev = ScheduleEventIn(title=ckpt, checkpoint=ckpt, start=start, end=end, model_key=mk)
        store.create(ev)

    settings = SimpleNamespace(
        schedule_path=schedule_path,
        reconcile_state_path=state_path,
        cache_path=cache_path,
    )

    monkeypatch.setattr(
        reconcile_job,
        "_fetch_hot_model_keys",
        lambda: {"mk_already_pinned", "mk_in_flight"},
    )
    deployed_batches: list[list[dict]] = []

    def fake_deploy(specs, *, sync=False):
        deployed_batches.append(specs)
        return {
            "deployments": [
                {"checkpoint": s["checkpoint"], "model_key": "mk_unpinned_hot", "status": "ok"}
                for s in specs
            ],
            "logs": [],
        }

    monkeypatch.setattr(ndif_client, "deploy", fake_deploy)
    monkeypatch.setattr(reconcile_job, "_notify_failures", lambda _failed: None)

    out = reconcile_job._reconcile_locked(settings, force=False)
    assert out["changed"] is True
    assert out["evicted"] == []
    assert out["deployed"] == ["mk_unpinned_hot"]
    assert len(deployed_batches) == 1
    assert [s["checkpoint"] for s in deployed_batches[0]] == ["org/unpinned-hot"]
