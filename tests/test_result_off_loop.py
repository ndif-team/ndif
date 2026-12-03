"""A model actor compresses and uploads a result off its event loop.

`run` shares the actor's loop with `cancel()` and `to_cache`, and a large result
takes seconds to compress and upload. A cancel that arrives meanwhile is served
at once, and the request, whose block has already finished, still completes.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip("ray", reason="the model actor is a Ray actor")
pytest.importorskip("nnsight", reason="the model actor wraps an nnsight model")

from nnsight.schema.response import Status

from ndif.services.ray.deployments.modeling.base import BaseModelDeployment


@pytest.mark.parametrize("step", ["prepare_result", "upload_bytes"])
def test_a_cancel_is_served_while_the_result_is_on_its_way(step):
    actor = object.__new__(BaseModelDeployment)
    actor.model_key, actor.replica_id, actor.cached = "m", "r", False
    actor.execution_timeout, actor.gpu_mem_bytes_by_id = None, {}
    actor.kill_switch, actor.kill_reason = asyncio.Event(), None
    actor.execution_ident = None
    actor.model = SimpleNamespace(
        _remoteable_set_env=lambda env: None,
        interleaver=SimpleNamespace(cancel=lambda: None),
    )
    statuses = []
    # No session, so the result goes to the object store.
    request = SimpleNamespace(
        id="r", session_id="", compress=True, env={}, api_key=None, email=None,
        respond=lambda status, *args, **kwargs: statuses.append(status),
    )

    def execute(request):
        actor.execution_ident = threading.get_ident()
        return b"result", 0.0

    actor.execute = execute
    actor.upload_bytes = lambda request, blob: "url"

    async def main():
        loop = asyncio.get_running_loop()
        work = getattr(actor, step)

        def cancelled_meanwhile(*args):
            asyncio.run_coroutine_threadsafe(actor.cancel(), loop).result(timeout=5)
            return work(*args)

        setattr(actor, step, cancelled_meanwhile)
        await actor.run(request)

    asyncio.run(main())

    assert statuses == [Status.RUNNING, Status.COMPLETED]
    assert not actor.kill_switch.is_set() and actor.kill_reason is None
