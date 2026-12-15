---
title: vLLM Deployments
one_liner: Serving a model through nnsight's vLLM integration — what changes for a client, how an operator deploys one, how its GPU memory and its concurrency are set, and what it does not do.
tags: [operating, vllm, ray, controller, queue, gotchas]
related: [docs/operating/models-and-deployment.md, docs/developing/adding-a-model-actor.md, docs/concepts/queue-and-scheduling.md, docs/concepts/auth-and-limits.md, docs/reference/env-vars.md, docs/reference/error-messages.md]
sources: [src/ndif/services/ray/vllm/model.py, src/ndif/services/ray/queue/replica.py, src/ndif/services/ray/deployments/modeling/base.py, src/ndif/services/ray/deployments/controller/cluster/cluster.py, src/ndif/services/ray/deployments/controller/cluster/deployment.py, src/ndif/common/errors.py]
---

# vLLM Deployments

## What this covers

`VLLMModelActor` (`src/ndif/services/ray/vllm/model.py`) serves a model with a
[vLLM](https://docs.vllm.ai) engine, through nnsight's `VLLM` class. Every other
actor runs one request at a time. This one runs many: each request's block runs
on its own thread in the actor, and the prompts it traces join the batch the
engine is running.

## What changes for a client

- The client traces with `nnsight.modeling.vllm.VLLM("<repo>")` and
  `remote=True`. The model key names that class
  (`nnsight.modeling.vllm.vllm.VLLM:<repo>`), so a vLLM deployment and a
  transformers deployment of one repo are two models. The module tree is vLLM's.
- Traces, invokes, `tracer.iter`, `model.logits`, `model.samples`,
  `tracer.result` and sessions work as on a local vLLM engine. A value one trace
  of a session hands to the next has to be saved, because the block runs in the
  engine's process.
- Only trusted requests are served. A request's interventions run inside the
  engine's process, next to the weights and to every other request's
  activations, and there is no runner for them. An untrusted request gets
  `UntrustedOnVLLMError` (`src/ndif/common/errors.py`).
- What a block prints is not sent back.
- A result can differ in its last bits from one run to the next, with what else
  the engine batched it with.

## Deploying one

Only an operator deploys a vLLM model, by giving the vLLM model key and the
actor class. With `ndif deploy -f`:

```yaml
models:
  - checkpoint: meta-llama/Llama-3.2-1B
    model_key: "nnsight.modeling.vllm.vllm.VLLM:meta-llama/Llama-3.2-1B"
    actor_class: ndif.services.ray.vllm.model.VLLMModelActor
    gpus: 1
    padding_bias: 16000000000
```

`ndif evict <checkpoint>` and `ndif scale <checkpoint>` build a transformers key
from the checkpoint, so they do not find a vLLM deployment. `ndif evict --all`
removes it with the rest.

A request for a vLLM key that no replica serves is refused (`Cluster.deploy`,
`src/ndif/services/ray/deployments/controller/cluster/cluster.py`): the default
actor cannot load it. Once a replica runs, autoscaling adds more like it.

vLLM pins `torch` and `transformers`, usually not to the versions the rest of
the cluster runs. Set `NDIF_VLLM_PYTHON` on the head node to the Python of an
environment that has vLLM, `nnsight[vllm]`, `ndif` and the cluster's Ray
version. The controller then starts the actor with it
(`VLLMModelDeployment.RUNTIME_ENV`, applied in `Deployment.create`). The
controller itself does not need vLLM. Clients need the server's vLLM version,
because it decides the module tree.

## GPU memory

The controller reserves memory for a vLLM replica as for any other: the weights,
plus `padding_factor`, plus `padding_bias`, split over `gpus` cards. That
reservation is the engine's memory. `VLLMModelDeployment.load_from_disk` gives
vLLM nine tenths of each card's reservation (`gpu_memory_utilization`), which
vLLM fills with the weights and its KV cache. The last tenth is left for what
interventions allocate. More than one card means vLLM tensor parallelism across
them.

So the padding decides how many tokens can be in flight. The engine logs the
result at start (`GPU KV cache size: … tokens`). It refuses to start when the KV
cache cannot hold one sequence of the model's full context: raise the padding,
or lower `max_model_len` (below).

`NDIF_VLLM_ENGINE_ARGS` is a JSON object passed to the engine, for every vLLM
replica on the cluster, and overrides what the actor derives:

```bash
NDIF_VLLM_ENGINE_ARGS='{"max_model_len": 8192, "max_num_seqs": 64}'
```

## Concurrency

`VLLMModelDeployment.capacity` is the engine's own limit: `max_num_queued_reqs`
if set, otherwise `max_num_seqs` (128 by default). The dispatcher's `Replica`
(`src/ndif/services/ray/queue/replica.py`) reads it when the actor is ready and
keeps that many requests in flight. The rest wait in NDIF's queue, where
position, priority and autoscaling work as for any model. `ndif queue` lists
every request a replica is running, and `ndif kill` stops one of them.

## What it does not do

- **It cannot be parked.** `CACHEABLE` is false: an evicted replica is removed.
- **One request can stall the others.** Every request's interventions run on the
  engine's one thread. A block that never returns holds it. When a request is
  stopped (timeout, `ndif kill`) and the engine then does not answer within
  30 s, `VLLMModelDeployment.probe` restarts the replica, and every request it
  was running gets an error. Set `NDIF_DEFAULT_EXECUTION_TIMEOUT_SECONDS`.
- **The reservation is not enforced.** vLLM stays inside its nine tenths, but
  what interventions allocate is not capped, as it is on other actors.
- **A start can fail next to a busy neighbour.** vLLM measures the card's free
  memory while it starts, and fails (`Error in memory profiling`) when another
  process on the card frees memory at that moment. Deploy again.

## Related

[Models and deployment](models-and-deployment.md) for the config fields;
[Adding a model actor](../developing/adding-a-model-actor.md) for the seams this
actor overrides; [Queue and scheduling](../concepts/queue-and-scheduling.md) for
the queue in front of it.
