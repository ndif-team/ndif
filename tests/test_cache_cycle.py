"""The model actor's HOT→WARM→HOT move (``to_cache`` / ``from_cache``) on one card.

No server and no Ray: a real gpt2 on a GPU in an actor built without its
constructor. Skips without a GPU or the gpt2 weights.
"""

from __future__ import annotations

import asyncio

import pytest

torch = pytest.importorskip("torch")
pytest.importorskip("ray", reason="the model actor is a Ray actor")
pytest.importorskip("nnsight", reason="the model actor wraps an nnsight model")
if not torch.cuda.is_available():
    pytest.skip("needs a CUDA device", allow_module_level=True)

from ndif.services.ray.deployments.modeling.base import BaseModelDeployment

REPO = "openai-community/gpt2"


@pytest.fixture
def actor():
    """gpt2 on card 0 as ``load_from_disk`` leaves it, with the whole card as its
    budget so the cap ``from_cache`` sets does not limit the rest of the run."""
    from nnsight import TransformersModel

    actor = object.__new__(BaseModelDeployment)
    actor.model_key, actor.replica_id, actor.cached = REPO, None, False
    actor.kill_switch, actor.kill_reason, actor.execution_ident = asyncio.Event(), None, None
    actor.gpu_mem_bytes_by_id = {0: torch.cuda.get_device_properties(0).total_memory}
    try:
        actor.model = TransformersModel(REPO, task="text-generation", device=0, dispatch=True)
    except Exception as error:  # no cached weights and no network, most likely
        pytest.skip(f"could not load {REPO}: {error}")
    actor.model._module.requires_grad_(False)
    return actor


def test_parking_raises_while_the_card_still_holds_memory(actor):
    # How bitsandbytes int8 keeps CB and SCB: a plain attribute .to() does not move.
    actor.model._module.lm_head.held = torch.empty(512 * 2**20, dtype=torch.uint8, device=0)

    with pytest.raises(RuntimeError, match="GPU 0 still holds"):
        asyncio.run(actor.to_cache())
