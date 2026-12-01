"""Which failures make a model actor restart itself.

A CUDA error that ends the process's CUDA context fails every later request on
that replica, and the replica fails them in milliseconds, so it takes requests
off the queue faster than the healthy ones. `format_error` has to flag these.
"""

from __future__ import annotations

import pytest

pytest.importorskip("ray", reason="the model actor is a Ray actor")
pytest.importorskip("nnsight", reason="the model actor wraps an nnsight model")

from ndif.services.ray.deployments.modeling.base import _is_unrecoverable_cuda_error

HINT = (
    "\nSearch for `{0}' in https://docs.nvidia.com/cuda/cuda-runtime-api/"
    "group__CUDART__TYPES.html for more information.\n"
)


@pytest.mark.parametrize(
    "reason",
    [
        "device-side assert triggered",
        "an illegal memory access was encountered",
        "unspecified launch failure",
        "uncorrectable ECC error encountered",
        # What both replicas on a card raised on every request after the card
        # reported a double-bit memory error (Xid 48).
        "unrecognized error code",
    ],
)
def test_an_error_that_ends_the_cuda_context_restarts_the_replica(reason):
    error = RuntimeError(f"CUDA error: {reason}" + HINT.format(reason))
    assert _is_unrecoverable_cuda_error(error)


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("CUDA out of memory. Tried to allocate 2.00 GiB. GPU 0 has"),
        RuntimeError("CUDA error: out of memory" + HINT.format("out of memory")),
        RuntimeError("CUDA error: invalid argument" + HINT.format("invalid argument")),
        ValueError("shape mismatch"),
    ],
)
def test_a_failure_the_replica_survives_does_not(error):
    assert not _is_unrecoverable_cuda_error(error)
