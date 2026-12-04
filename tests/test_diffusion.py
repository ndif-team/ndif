"""Serving a diffusers pipeline wrapped in nnsight's ``DiffusionModel``.

The actor loads a pipeline as it loads any key, on one card, then turns its
safety checker off; WARM->HOT moves it back with ``.to``. An untrusted request is
refused, the status reads the repo id off the key, and the model-op commands
take the wrapper class.

The load and restore cases need a CUDA device and the tiny pipeline in the
Hugging Face cache. No server.
"""

from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest
import torch

pytest.importorskip(
    "boto3", reason="the server package's imports need the server's dependencies"
)
pytest.importorskip("diffusers")

from click.testing import CliRunner
from nnsight.modeling.diffusion import DiffusionModel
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
        images = model.output.save()
    return sample, images


@needs_cuda
def test_a_loaded_pipeline_runs_without_its_safety_checker(monkeypatch):
    from diffusers.pipelines.stable_diffusion.safety_checker import (
        StableDiffusionSafetyChecker,
    )
    from transformers import CLIPConfig

    # The tiny repo ships none. This one cannot read the pipeline's 224px images,
    # so a run that reaches it raises.
    tiny = {"hidden_size": 32, "intermediate_size": 37, "num_attention_heads": 4, "num_hidden_layers": 2}
    checker = StableDiffusionSafetyChecker(
        CLIPConfig(text_config=tiny, vision_config={**tiny, "image_size": 32, "patch_size": 4}, projection_dim=32)
    )
    load = HuggingFaceModel.from_model_key
    monkeypatch.setattr(
        HuggingFaceModel, "from_model_key", lambda key, **kwargs: load(key, safety_checker=checker, **kwargs)
    )

    model = actor().load_from_disk()

    _, images = run(model)
    assert images.nsfw_content_detected is None
    assert model._module.safety_checker is checker
    model._remoteable_set_env({"task": "image-to-image"})
    assert model.pipeline.safety_checker is None


@needs_cuda
def test_a_parked_pipeline_comes_back_on_its_card():
    restored = actor()
    model = restored.model = restored.load_from_disk()
    sample, _ = run(model)
    model._module.to("cpu")

    restored.from_cache(restored.gpu_mem_bytes_by_id)

    assert {str(p.device) for p in model._module.parameters()} == {"cuda:0"}
    torch.testing.assert_close(run(model)[0], sample)


def test_an_untrusted_request_is_refused():
    from ndif.common.errors import UntrustedOnDiffusionError
    from ndif.services.ray.sandbox.model import SandboxModelDeployment

    deployment = object.__new__(SandboxModelDeployment)
    deployment.model = DiffusionModel(REPO)

    with pytest.raises(UntrustedOnDiffusionError, match="trusted access only"):
        deployment.run_in_runner(SimpleNamespace())


def test_the_status_reads_the_repo_id_off_the_key(monkeypatch):
    # A pipeline has no transformers config to read it from.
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
