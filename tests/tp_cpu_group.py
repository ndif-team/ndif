"""A two-rank tensor-parallel group on the CPU, over gloo, for ``test_program_ir_offline.py``.

Not a test module. Rank 0 is a real ``TPModelDeployment`` driving a real
``ShardGroup``, whose shard process runs ``ndif.services.ray.tp.shard``'s
``main`` through this file::

    python tp_cpu_group.py rank0 MODEL_KEY DIR NAME...   # executes DIR/NAME.bin in order
    python tp_cpu_group.py shard --socket ...            # what ShardGroup launches

Rank 0 writes ``DIR/NAME.frame`` for each request that ran and ``DIR/outcomes.json``
with how each one ended and whether the group settled after it.
"""

import os
import sys

# Before torch: transformers puts the mesh on the CPU only when no CUDA device is visible.
os.environ["CUDA_VISIBLE_DEVICES"] = ""

import json  # noqa: E402
import subprocess  # noqa: E402

import torch  # noqa: E402

HERE = os.path.abspath(__file__)


def _on_cpu() -> None:
    # The actor and its shards pin a CUDA device, synchronize it, and keep the abort
    # flag on it; these are their only CUDA calls, and gloo broadcasts a CPU flag.
    torch.cuda.set_device = lambda device: None
    torch.cuda.synchronize = lambda device=None: None
    torch.cuda.current_device = lambda: "cpu"


def shard() -> int:
    _on_cpu()
    from ndif.services.ray.tp import shard as module

    sys.argv = [module.__file__, *sys.argv[2:]]
    return module.main()


def rank0(model_key: str, directory: str, names: list[str]) -> int:
    _on_cpu()
    from ndif.common.schema.request import BackendRequestModel
    from ndif.services.ray.tp import host
    from ndif.services.ray.tp.common import AbortController, load_sharded_model, rank_env
    from ndif.services.ray.tp.model import TPModelDeployment

    popen = subprocess.Popen

    def spawn(command: list[str], **kwargs):
        # ShardGroup runs `python -m ndif.services.ray.tp.shard ARGS`; run it through `shard` above.
        start = command.index("ndif.services.ray.tp.shard") + 1
        return popen([command[0], HERE, "shard", *command[start:]], **kwargs)

    host.subprocess.Popen = spawn
    group = host.ShardGroup(model_key=model_key, gpu_ids=[0, 1], dtype="float32", tp_size=2)
    os.environ.update(rank_env([0, 1], 0, group.master_port))
    os.environ["CUDA_VISIBLE_DEVICES"] = ""
    group.start()
    model = load_sharded_model(model_key, "float32", tp_size=2)
    group.wait_ready()

    # What `load_from_disk` and `BaseModelDeployment.__init__` set, minus the GPU bookkeeping.
    deployment = TPModelDeployment.__new__(TPModelDeployment)
    deployment.model_key, deployment.model, deployment.dtype = model_key, model, torch.float32
    deployment._program_cache = {}
    deployment.group, deployment.abort = group, AbortController(model._module, source=True)

    outcomes: dict = {"sharded": model.interleaver.fragments.enabled}
    try:
        for name in names:
            with open(os.path.join(directory, f"{name}.bin"), "rb") as file:
                request = BackendRequestModel(model_key=model_key, format="program_ir", payload=file.read())
            error = None
            try:
                frame, _ = deployment.execute(request)
                with open(os.path.join(directory, f"{name}.frame"), "wb") as file:
                    file.write(frame)
            except Exception as exception:  # noqa: BLE001 -- reported to the test, which asserts on it
                error = f"{type(exception).__name__}: {exception}"
            outcomes[name] = {
                "error": error,
                "committed": deployment.committed,
                "stood_down": deployment.stood_down,
                "settled": deployment._await_shards(),
            }
    finally:
        group.stop()
    with open(os.path.join(directory, "outcomes.json"), "w") as file:
        json.dump(outcomes, file)
    return 0


if __name__ == "__main__":
    if sys.argv[1] == "shard":
        sys.exit(shard())
    sys.exit(rank0(sys.argv[2], sys.argv[3], sys.argv[4:]))
