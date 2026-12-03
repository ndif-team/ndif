"""Unit tests for `services/ray/deployments/modeling/util.py`.

Pure functions over synthetic numbers, plus one thread helper driven by a
socket pair and one refused allocation on a GPU when there is one — no Ray, no
server — unlike the rest of the suite. One
class per helper; add a class alongside as helpers grow.
"""

from __future__ import annotations

import asyncio
import socket
import threading

import pytest

# The helpers are leaves, but the wire models they feed subclass nnsight's, and
# a bare ImportError here would abort collection for the whole directory. Skip
# instead, as test_placement.py does for the server's own dependencies.
pytest.importorskip("nnsight", reason="the wire models subclass nnsight's")

from ndif.common.schema.request import BackendRequestModel
from ndif.common.schema.response import Status
from ndif.services.ray.deployments.modeling.util import (
    _REFUSALS,
    alloc_shortfall,
    get_downloaded_models,
    gpu_baselines,
    is_oom,
    kill_thread,
    request_meta,
    run_on_own_thread,
    watch_refusals,
)
from ndif.services.ray.sandbox.driver import RunnerError
from ndif.services.ray.sandbox.wire import recvn


def message_error(message: str) -> BaseException:
    """A torch OOM carrying ``message`` -- what the actor is handed to report on."""
    import torch

    return torch.cuda.OutOfMemoryError(message)


class TestRequestMeta:
    """What a finished job reports back about its own cost.

    `request_meta` turns the actor's raw measurements — `gpu_peaks` output and a
    wall clock in ms — into the dict that rides on the COMPLETED response as
    nnsight's `ResponseModel.meta`.

    Worth testing because the figures are unverifiable at runtime: a wrong
    denominator or a stringified key doesn't fail anything, it just quietly tells
    every user something untrue about what their block cost.
    """

    GB = 1024**3

    # One assigned card, 40 GB of it, holding 30 GB of weights: 10 GB of headroom.
    ONE_CARD = {0: 40 * GB}
    # The request peaked 2 GB allocated and 4 GB reserved above the resident
    # weights.
    ONE_PEAK = {0: (30 * GB, 32 * GB, 34 * GB)}

    # -- the per-device figures --------------------------------------------

    def test_bytes_are_measured_above_the_resident_weights(self):
        # Not the device's total usage: the 30 GB of weights are the actor's.
        meta = request_meta(self.ONE_PEAK, self.ONE_CARD, exec_ms=1000)
        assert meta["max_mem_by_gpu"] == {"0": 2 * self.GB}

    def test_percent_is_against_the_headroom_the_request_had(self):
        # 4 GB reserved of the 10 GB left over once the weights are subtracted:
        # the cap counts reserved bytes, not allocated ones.
        meta = request_meta(self.ONE_PEAK, self.ONE_CARD, exec_ms=1000)
        assert meta["max_mem_pct_by_gpu"] == {"0": 40.0}

    def test_scalar_is_the_worst_pressured_device(self):
        meta = request_meta(
            {
                0: (30 * self.GB, 31 * self.GB, 31 * self.GB),
                1: (30 * self.GB, 34 * self.GB, 34 * self.GB),
            },
            {0: 40 * self.GB, 1: 40 * self.GB},
            exec_ms=1000,
        )
        assert meta["max_mem_by_gpu"] == {"0": self.GB, "1": 4 * self.GB}
        assert meta["max_memory_usage"] == 4 * self.GB

    def test_freed_memory_does_not_go_negative(self):
        # A peak below the baseline means the block freed weights-adjacent memory;
        # a negative footprint is meaningless, so it floors at zero.
        meta = request_meta(
            {0: (30 * self.GB, 29 * self.GB, 30 * self.GB)}, self.ONE_CARD, exec_ms=1
        )
        assert meta["max_mem_by_gpu"] == {"0": 0}
        assert meta["max_mem_pct_by_gpu"] == {"0": 0.0}

    # -- runtime -----------------------------------------------------------

    def test_runtime_is_seconds_not_the_actors_milliseconds(self):
        assert request_meta({}, {}, exec_ms=1500)["runtime"] == 1.5

    def test_unmeasured_runtime_is_none(self):
        assert request_meta({}, {}, exec_ms=None)["runtime"] is None

    # -- degenerate inputs: none of these may raise ------------------------
    # The report is best-effort. It is never the thing that fails a job that
    # already succeeded.

    def test_no_headroom_reports_zero_percent_rather_than_dividing(self):
        # Weights already fill the assignment — the percentage has no denominator.
        meta = request_meta(
            {0: (40 * self.GB, 41 * self.GB, 41 * self.GB)}, self.ONE_CARD, exec_ms=1
        )
        assert meta["max_mem_pct_by_gpu"] == {"0": 0.0}
        assert meta["max_mem_by_gpu"] == {"0": self.GB}  # the bytes are still real

    def test_unknown_assignment_reports_zero_percent(self):
        # gpu_peaks saw a device the actor has no budget recorded for.
        meta = request_meta({3: (0, self.GB, self.GB)}, self.ONE_CARD, exec_ms=1)
        assert meta["max_mem_pct_by_gpu"] == {"3": 0.0}

    def test_no_cuda_still_reports(self):
        # gpu_baselines/gpu_peaks return nothing off-GPU. The runtime is still
        # worth having, so the report is emitted with the memory fields empty.
        assert request_meta({}, {}, exec_ms=250) == {
            "runtime": 0.25,
            "max_memory_usage": 0,
            "max_mem_by_gpu": {},
            "max_mem_pct_by_gpu": {},
        }

    # -- string GPU keys ---------------------------------------------------
    # A response reaches the client as JSON *or* as torch.save bytes, and only
    # JSON stringifies dict keys. Emitting strings is what makes the two agree.

    def test_keys_are_strings_not_ints(self):
        meta = request_meta(self.ONE_PEAK, self.ONE_CARD, exec_ms=1)
        assert list(meta["max_mem_by_gpu"]) == ["0"]
        assert list(meta["max_mem_pct_by_gpu"]) == ["0"]

    def test_both_wire_routes_produce_the_same_report(self):
        from nnsight.schema.response import ResponseModel

        request = BackendRequestModel(model_key="m", id="job")
        response = request.response(
            Status.COMPLETED, data=None, meta=request_meta(self.ONE_PEAK, self.ONE_CARD, 1)
        )
        # JSON frame (a url result, or a non-blocking job's stored status) vs the
        # pickled frame (the result blob riding along on the response).
        as_json = ResponseModel.model_validate_json(response.model_dump_json())
        as_pickle = ResponseModel.unpickle(response.pickle())
        assert as_json.meta == as_pickle.meta == response.meta

    # -- the optional out-of-memory key ------------------------------------

    def test_no_shortfall_without_an_exception(self):
        # A COMPLETED job. The key's absence is the answer to "did this run out
        # of memory".
        meta = request_meta(self.ONE_PEAK, self.ONE_CARD, exec_ms=1000)
        assert "alloc_shortfall_by_gpu" not in meta

    def test_an_ordinary_failure_reports_no_shortfall(self):
        meta = request_meta(
            self.ONE_PEAK, self.ONE_CARD, 1000, ValueError("shape mismatch")
        )
        assert "alloc_shortfall_by_gpu" not in meta

    def test_an_oom_adds_the_shortfall(self, monkeypatch):
        monkeypatch.setitem(_REFUSALS, 0, (20 * self.GB, 40 * self.GB, 30 * self.GB))
        meta = request_meta(
            self.ONE_PEAK,
            self.ONE_CARD,
            1000,
            message_error("Tried to allocate 20.00 GiB. GPU 0 has ..."),
        )
        # 40 GiB assigned, 30 reserved -> 10 free; a 20 GiB ask is 10 GiB short.
        assert meta["alloc_shortfall_by_gpu"] == {"0": 10 * self.GB}
        # ...and the rest of the report is unchanged by it.
        assert meta["max_mem_by_gpu"] == {"0": 2 * self.GB}

    def test_an_oom_in_another_process_reports_no_shortfall(self):
        # A sandbox runner's OOM arrives as text. This process refused nothing,
        # so it has no figures for it.
        gpu_baselines({})
        error = RunnerError(
            "CUDA out of memory. Tried to allocate 8.00 GiB. GPU 0 has ...",
            "OutOfMemoryError",
        )
        meta = request_meta(self.ONE_PEAK, self.ONE_CARD, 1000, error)
        assert meta["alloc_shortfall_by_gpu"] is None

    # -- it actually rides on the response ---------------------------------

    def test_completed_carries_the_report(self):
        request = BackendRequestModel(model_key="m", id="job")
        meta = request_meta(self.ONE_PEAK, self.ONE_CARD, exec_ms=1000)
        assert request.response(Status.COMPLETED, "done", meta=meta).meta == meta

    def test_other_statuses_carry_none(self):
        # Only the response that ends the job has anything to report.
        request = BackendRequestModel(model_key="m", id="job")
        assert request.response(Status.RUNNING, "started").meta is None


class TestAllocShortfall:
    """How far past its allowance a refused allocation reached, per device.

    The size of the refused allocation on its own doesn't say what to do about
    it: asking for 2 GB with 1.9 GB free and asking for it with nothing free are
    the same number and completely different problems. This is the difference.
    """

    GB = 1024**3

    def test_reads_torchs_figures_at_the_refusal(self):
        # The observer is a private torch call: if an upgrade renames it or
        # changes what it passes, this is what says so.
        import torch

        if not torch.cuda.is_available():
            pytest.skip("needs a GPU")
        watch_refusals()
        gpu_baselines({})
        # A cached block the allocator releases before it refuses, so it does
        # not count against the allowance.
        torch.empty(64 * 1024**2, dtype=torch.uint8, device="cuda")
        with pytest.raises(torch.cuda.OutOfMemoryError):
            torch.empty(1024**4, dtype=torch.uint8, device="cuda")

        device = torch.cuda.current_device()
        allowed = torch.cuda.mem_get_info(device)[1]
        reserved = torch.cuda.memory_reserved(device)
        assert alloc_shortfall() == {str(device): 1024**4 - (allowed - reserved)}

    def test_forgets_a_refusal_from_before_the_request(self, monkeypatch):
        monkeypatch.setitem(_REFUSALS, 0, (2 * self.GB, self.GB, 0))
        gpu_baselines({})
        assert alloc_shortfall() is None

    def test_floors_at_zero(self, monkeypatch):
        # The request would have fit in what was free -- nothing to report
        # rather than a negative shortfall.
        monkeypatch.setitem(_REFUSALS, 0, (self.GB, 8 * self.GB, 0))
        assert alloc_shortfall() == {"0": 0}


class TestGetDownloadedModels:
    """Which HF cache entries show up as COLD models."""

    @pytest.fixture
    def cache(self, tmp_path, monkeypatch):
        import huggingface_hub.constants

        monkeypatch.setattr(huggingface_hub.constants, "HF_HUB_CACHE", str(tmp_path))
        return tmp_path

    @staticmethod
    def add(cache, name, *files):
        snapshot = cache / name / "snapshots" / "abc123"
        snapshot.mkdir(parents=True)
        for file in files:
            (snapshot / file).touch()

    def test_lists_models_with_weights(self, cache):
        self.add(cache, "models--meta-llama--Llama-3.1-8B", "model.safetensors")
        self.add(cache, "models--openai-community--gpt2", "model.safetensors")

        assert sorted(get_downloaded_models()) == [
            "meta-llama/Llama-3.1-8B",
            "openai-community/gpt2",
        ]

    def test_skips_stubs_datasets_and_repos_without_snapshots(self, cache):
        self.add(cache, "models--org--stub", "tokenizer.config")
        self.add(cache, "datasets--mib-bench--ioi", "data.parquet")
        (cache / "models--org--partial" / "blobs").mkdir(parents=True)
        (cache / ".locks").mkdir()

        assert get_downloaded_models() == []

    def test_a_missing_cache_lists_nothing(self, cache):
        cache.rmdir()

        assert get_downloaded_models() == []


class TestIsOom:
    """Which failures get the memory report attached."""

    def test_recognizes_the_torch_error_by_type(self):
        import torch

        assert is_oom(torch.cuda.OutOfMemoryError("CUDA out of memory."))

    def test_recognizes_a_wrapped_one_by_message(self):
        # A block can re-raise its own way out of a nested call and still be the
        # same failure.
        assert is_oom(RuntimeError("CUDA out of memory. Tried to allocate 2 GiB"))

    def test_an_ordinary_failure_is_not_an_oom(self):
        assert not is_oom(ValueError("shape mismatch"))


class TestRunOnOwnThread:
    """A ``kill_thread`` that lands after the block has finished fails no later work.

    Replays an untrusted timeout (EOF ends the block, then the injection) and
    checks the next ``asyncio.to_thread`` call still completes.
    """

    def test_a_late_interrupt_fails_only_its_own_request(self):
        async def scenario():
            # The host end of a runner's socket: the block parks in recv on it,
            # as the sandboxed host thread does.
            host, runner = socket.socketpair()
            idents = []

            def block():
                idents.append(threading.get_ident())
                return recvn(host, 1)

            job = run_on_own_thread(block, name="execute-a")
            runner.close()  # Sandbox.stop(): EOF ends the block
            with pytest.raises(ConnectionError):
                await job

            kill_thread(idents[0])  # the interrupt that arrives after it
            # The next request's work on this loop's pooled threads completes.
            assert await asyncio.to_thread(lambda: "next request") == "next request"
            host.close()

        # Bounded, so a regression fails here rather than hanging the suite.
        asyncio.run(asyncio.wait_for(scenario(), timeout=5))
