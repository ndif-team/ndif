"""Serving a diffusers pipeline wrapped in nnsight's ``DiffusionModel``.

The load, restore and sandbox cases need a CUDA device and the tiny pipeline
in the Hugging Face cache. No server.
"""

from __future__ import annotations

import importlib
import io
from types import SimpleNamespace

import pytest
import torch

pytest.importorskip(
    "boto3", reason="the server package's imports need the server's dependencies"
)
pytest.importorskip("diffusers")

from click.testing import CliRunner
from nnsight.modeling.huggingface import HuggingFaceModel

from ndif.services.ray.deployments.modeling.base import BaseModelDeployment

REPO = "hf-internal-testing/tiny-stable-diffusion-torch"
KEY = f'nnsight.modeling.diffusion.DiffusionModel:{{"repo_id": "{REPO}", "revision": null}}'

needs_cuda = pytest.mark.skipif(not torch.cuda.is_available(), reason="needs a CUDA device")


def actor():
    """The actor for ``KEY``, built without Ray, with card 0 as its budget."""
    actor = object.__new__(BaseModelDeployment)
    actor.model_key, actor.replica_id, actor.dtype_name = KEY, None, "bfloat16"
    actor.gpu_mem_bytes_by_id = {0: torch.cuda.get_device_properties(0).total_memory}
    return actor


def run(model):
    with model.trace("a photo of a cat", seed=0):
        sample = model.unet.output[0].save()
    return sample


@needs_cuda
def test_a_loaded_pipeline_has_its_safety_checker_off(monkeypatch):
    from diffusers.pipelines.stable_diffusion.safety_checker import StableDiffusionSafetyChecker
    from transformers import CLIPConfig

    # The tiny repo ships none.
    tiny = {"hidden_size": 32, "intermediate_size": 37, "num_attention_heads": 4, "num_hidden_layers": 2}
    checker = StableDiffusionSafetyChecker(CLIPConfig(text_config=tiny, vision_config=tiny, projection_dim=32))
    load = HuggingFaceModel.from_model_key
    monkeypatch.setattr(HuggingFaceModel, "from_model_key", lambda key, **kwargs: load(key, safety_checker=checker, **kwargs))

    model = actor().load_from_disk()

    assert model.pipeline.safety_checker is None
    assert model._module.safety_checker is checker


@needs_cuda
def test_a_parked_pipeline_comes_back_on_its_card():
    restored = actor()
    model = restored.model = restored.load_from_disk()
    sample = run(model)
    model._module.to("cpu")

    restored.from_cache(restored.gpu_mem_bytes_by_id)

    torch.testing.assert_close(run(model), sample)


@needs_cuda
def test_an_untrusted_request_reads_each_invokes_own_rows():
    from test_sandbox_host import Capture, deployment_for, request_for

    model = actor().load_from_disk()
    capture = Capture()
    with model.trace(num_images_per_prompt=2, backend=capture) as tracer:
        with tracer.invoke("a photo of a cat"):
            one = model.unet.output[0].save()
        with tracer.invoke(["a dog", "a fox"]):
            two = model.unet.output[0].save()

    deployment = deployment_for(model)
    try:
        data, _ = deployment.run_in_runner(request_for(capture.blob, []))
    finally:
        deployment.discard_sandbox()
        deployment.close()

    saved = torch.load(io.BytesIO(data), weights_only=False)
    # Two images per prompt, doubled by guidance.
    assert (len(saved["one"]), len(saved["two"])) == (4, 8)


def test_the_status_reads_the_repo_id_off_the_key(monkeypatch):
    from ndif.services.ray.deployments.controller import controller as controller_mod

    hot = SimpleNamespace(
        name=f"r1:ModelActor:{KEY}", model_key=KEY, replica_id="r1", loading=False,
        deployment_level=SimpleNamespace(name="HOT"), pinned=True, dtype=None,
        execution_timeout_seconds=None, size_bytes=1, actor_class=None, gpus=None,
    )
    warm = SimpleNamespace(name=f"r2:ModelActor:{KEY}", model_key=KEY, replica_id="r2")
    monkeypatch.setattr(controller_mod, "list_actors", lambda **kwargs: [])
    monkeypatch.setattr(controller_mod, "get_downloaded_models", lambda: [REPO])
    node = SimpleNamespace(
        iter_deployments=lambda: [(KEY, "r1", hot)],
        iter_cache=lambda: [(KEY, "r2", warm)],
        gpu_resources=SimpleNamespace(gpus=[]),
        deployments={},
    )
    entry = SimpleNamespace(config=None, revision=None, n_params=1)
    controller = SimpleNamespace(
        cluster=SimpleNamespace(nodes={"id": node}, evaluator=SimpleNamespace(cache={KEY: entry})),
        minimum_deployment_time_seconds=None,
    )

    deployments = controller_mod._ControllerActor.status(controller)["deployments"]

    assert deployments[hot.name]["repo_id"] == deployments[warm.name]["repo_id"] == REPO
    assert REPO not in deployments  # not listed again as COLD


@pytest.mark.parametrize("command", ["deploy", "evict", "scale", "restart"])
def test_a_command_mints_the_key_with_the_envoy_class(command, monkeypatch):
    minted = []

    def get_model_key(checkpoint, revision, envoy_class, *args, **kwargs):
        minted.append(envoy_class)
        raise RuntimeError("stop here")

    lib = importlib.import_module(f"ndif.cli.lib.{command}")
    monkeypatch.setattr(lib, "get_model_key", get_model_key)
    # evict and scale connect before they mint.
    monkeypatch.setattr(lib, "ensure_ray_connected", lambda *args: None)
    monkeypatch.setattr("ndif.common.providers.ray.get_controller_actor_handle", lambda: None)
    cli = getattr(importlib.import_module(f"ndif.cli.commands.{command}"), command)

    CliRunner().invoke(cli, [REPO, "--envoy-class", "nnsight.modeling.diffusion.DiffusionModel"])

    assert minted == ["nnsight.modeling.diffusion.DiffusionModel"]
