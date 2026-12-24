---
title: Sandbox Execution
one_liner: Why a request's traced block runs in a separate process from the model, how the two stay in lockstep over a socket, and what that means for your code.
tags: [concepts, sandbox, ray]
related: [docs/developing/sandbox-internals.md, docs/concepts/request-lifecycle.md, docs/concepts/auth-and-limits.md, docs/developing/model-actor.md, docs/reference/error-messages.md]
sources: [src/ndif/services/ray/sandbox/model.py, src/ndif/services/ray/sandbox/wire.py, src/ndif/services/ray/sandbox/share.py, src/ndif/services/ray/sandbox/adapters.py, src/ndif/services/ray/sandbox/controls.py, src/ndif/services/ray/sandbox/execute.py, src/ndif/services/ray/sandbox/host.py, src/ndif/services/api/auth.py, src/ndif/common/schema/request.py, src/ndif/common/errors.py, src/ndif/services/ray/sandbox/egress.py]
---

# Sandbox Execution

## What this covers

**The sandbox is process separation, not a security boundary.** This page is the
mental model for where a remote trace actually runs: which process executes the
user's block, which process holds the weights, what travels between them, and
what that costs. The wire protocol and code walk are in
[Sandbox internals](../developing/sandbox-internals.md).

## The constraint

A remote request carries **arbitrary Python** — the body of the user's
`with model.trace(...)` block, serialized by nnsight and shipped to the server.
Running it in the model actor process means untrusted code sitting in the same
address space as the weights, the actor's credentials, and Ray's control plane.
Moving the model instead is not an option: it is tens of gigabytes on GPUs the
actor spent minutes loading.

So the block moves and the model stays. The hard part is that the two are
**interleaved, not sequential**: nnsight lets the block read and edit activations
*while the forward pass is running* (`hidden = model.layer.output`,
`model.layer.output = ...`). Locally that interleaving is a greenlet switch on one
thread. On NDIF it has to happen across a process boundary, without changing what
the user's code sees.

## First: is the request trusted?

Only a pickled trace (`format="pickle"`) that is untrusted, on a sandbox actor
class, reaches a runner. A trusted one runs in the model actor process, the
plain in-process path, unless `NDIF_ALLOW_TRUSTED_PICKLE=0` sends it to a runner
too. A `format="program_ir"` request never reaches a runner, whoever sent it:
it carries no Python, and the model actor decodes it without unpickling and
verifies it before it runs ([Auth and Limits](auth-and-limits.md#verified-programs)). The fork is
`SandboxModelDeployment.execute` (`src/ndif/services/ray/sandbox/model.py`
`_runs_in_process`).
How the flag is set — including the auth-off default of trusted, which means a
bare `just up` never exercises the sandbox unless a request sends
`tags: []` — and which actor classes fork at all are in
[Auth and Limits](auth-and-limits.md#the-trusted-flag).

The model has to be on a GPU, because the two processes share activations as GPU
memory. An untrusted trace to a model that is not on a GPU fails with
`UntrustedOnCPUError` (`src/ndif/common/errors.py`), raised by
`SandboxModelDeployment.run_in_runner`.

The sandbox reuses nnsight's own mediator, batching, and cache machinery rather
than reimplementing it, so activations behave as they do in-process. Backward
passes over activations and over the block's own tensors match the trusted path,
with some forms refused. Weights do not behave as they do in-process: on the
untrusted path weight reads fail, weight edits and training loops over the
model's parameters are no-ops, and gradients of the weights are refused, because
the runner holds a weightless meta model (see
[what the untrusted path cannot do](auth-and-limits.md#the-trusted-flag)).

## The picture

```mermaid
flowchart LR
  subgraph actor["model actor process"]
    M["weights on GPU<br/>forward pass running"]
    X["one proxy per worker<br/>knows which rows, which occurrence"]
  end
  subgraph runner["runner process"]
    W["one greenlet worker per invoke,<br/>each parked on a location"]
  end
  M --- X
  X <-->|"Unix socket: resume / park"| W
  M -. "GPU memory of the values a worker reads" .- W
```

Each `tracer.invoke(...)` block (and each registered edit) becomes one **greenlet
worker** in the runner process. A worker runs until it needs something from the
model — say `model.transformer.h[0].output` — then **parks** on that location and
stops. On the host, one proxy per worker sits inside the model's real interleaver.
When the forward pass reaches a location a worker is parked on, the proxy hands
the worker the value, the worker wakes up, runs to its next park, and hands
control back. The forward pass then continues.

The turn-taking is exactly nnsight's local behavior, with a socket round trip
where a greenlet switch would be. Workers still do not run in parallel; they still
must request locations in forward-pass order; `OutOfOrderError` still means a
worker asked for something the model already ran past.

## What crosses, and what doesn't

The socket carries messages. A tensor on a GPU does not cross as bytes: the
message carries an id and where the tensor's memory is, and the other process
builds a tensor over the same memory (`src/ndif/services/ray/sandbox/wire.py`
`Link.describe`; `src/ndif/services/ray/sandbox/share.py` `export`). A tensor
that is not on a GPU crosses as a copy.

| Crosses the socket | Stays put |
|---|---|
| the serialized request payload (host → runner, once) | the model, its weights, and its module tree — host only |
| for an activation a worker is actually parked on, an id and where its memory is, narrowed to that invoke's rows; the worker's tensor is over the forward's own memory | every other activation the forward produces |
| for a worker's replacement value on a swap, an id and where its memory is; the forward uses the tensor where the runner allocated it. An in-place edit of a value the worker read sends nothing | invoke inputs: they ship raw and the host's tokenizer / pipeline assembles them (the runner's own tokenizer is a local copy, used only by the block) |
| ad-hoc module calls (`model.lm_head(h)`) as a request/response | the module itself — the host runs its forward and returns the output |
| `tracer.cache()` hits, filtered and moved off-device on the host | untargeted locations — a cache never ships what it wouldn't keep |
| the block's stdout, one line at a time, surfaced as `LOG` responses | — |
| the final `torch.save` blob of saved values (runner → host; the host compresses and returns it, same as the trusted path) | — |

The runner holds **no weights**. It does hold a *meta* model — built from the model
key when the runner starts — so when the request is deserialized there, the module
tree, tokenizer and pipeline resolve to weightless local objects, and the
interleaver resolves to one wired to the socket. Structural work (tokenizing,
walking the tree) happens in the runner; anything that needs a real activation is
still a message, because the meta modules have no values to give.

## What it implies

**Latency is per-interaction, not per-request.** A read is one socket round trip
that carries no values: a resume goes out, and the worker's next park comes back.
An in-place edit sends nothing. A trace that reads one layer costs almost nothing
extra; a trace that reads every layer on every generated token pays that per
location per step. A location no worker is parked on costs nothing — it never
crosses. If a trace is slower than expected, count its parks, not its lines.

**Values you read are the forward's own tensors.** A GPU tensor handed to your
block is a tensor over the host's memory. An in-place edit (`output[:] = 0`)
lands on the host at that moment, whenever the block makes it, and reaches
everything the forward does with that tensor. A tensor that is not on a GPU
crosses as a copy, and an in-place edit of a copy stays in the process that made
it. A container you read is a new container, so a different object put into it
(`kwargs["mask"] = None`) changes only the block's own; assign the location
instead (`layer.inputs = ...`).

**An in-place edit of a weight is lost.** A value you read can hold one of
the model's own weights or buffers: an argument of an operation under `.source`
(the `weight` passed to `F.layer_norm`), or the input or output of a module that
passes the tensor on. Shared, an edit of it would stay in the model for
every later request, so the host shares a clone of any tensor stored where a
parameter or buffer is (`src/ndif/services/ray/sandbox/wire.py` `Link.describe`).
The edit lands on the clone and is lost, with no error. To change such a value
for one forward pass, assign the location a new value.

**Everything you touch has to be picklable, both ways.** The block itself is
serialized by nnsight's source-based pickler (see
`docs/developing/nnsight-integration.md`), and on top of that every value crossing
the sandbox socket is pickled, with each tensor in it replaced as above. A closure
over an unpicklable object fails here even if it would have worked in-process.

**Your code is ordinary Python otherwise.** It runs in a real Python process: it
can import, allocate, and print. It does *not* inherit the actor's environment —
the runner starts with an allowlist (`RUNNER_ENV` in
`src/ndif/services/ray/sandbox/host.py`) covering the loader and locale basics,
`CUDA_VISIBLE_DEVICES`, the cache locations, and `OMP_NUM_THREADS`, and
nothing else.

## What the separation is — and is not

- **It is** a separate OS process that reaches the actor's Python objects only
  through a narrow message protocol, with no handle on them or on the model.
- **It is** fresh per request: the pool hands out a runner that has never run user
  code and stops it when the request ends, so compiled blocks, globals, and module
  state do not carry from one request to the next. Runners are forked from a
  template process that never runs user code either. What a block writes to the
  shared filesystem does persist.
- **It is** started with an allowlisted environment, so `HF_TOKEN`,
  `NDIF_INFLUX_TOKEN`, `NDIF_POSTGRES_URL` and object-store credentials are not
  inherited.
- **It is**, where the deployment sets `NDIF_SANDBOX_EGRESS`, off the host's
  network: a block reaches an egress proxy, whose policy decides what it may
  fetch
  ([Configuration](../operating/configuration.md#confining-untrusted-code-to-an-egress-proxy)).
  Unset, which is the default, a block has the host's network.
- **It is not** a separation of GPU memory. The runner is handed pieces of the
  actor's CUDA allocations, and CUDA opens an allocation whole. PyTorch places
  many tensors in each allocation, so the runner can read and write whatever
  shares an allocation with a tensor it was given: other activations, and the
  model's weights. The clone of a weight keeps a block from editing one by
  accident and does not stop a block that goes looking. This exposure is
  accepted.
- **It is not** hardened beyond that. The runner is a child process with the
  actor's user, filesystem and visible GPUs. There is no seccomp filter, rlimit
  or filesystem jail, and secrets reachable by those means are not shown to be
  out of reach.

Treat it as a seam that hardening can be added behind, not as a boundary you can
lean on for adversarial code.

## Sharp edges

- **A worker parked on a location the forward never reaches.** The location was
  never visited, or was visited before the worker asked. After the forward
  finishes, the host tells the runner to raise `OutOfOrderError` inside that
  worker, so the traceback points at the waiting line. An open-ended
  `tracer.iter[:]` that outran the model is the one exception: the worker is
  unwound and a warning is issued, and values from steps that did run are kept.
- **`print` is not free and not immediate.** Each complete line becomes its own
  message and its own `LOG` response to the client. A partial line without a
  newline only flushes when the block ends.
- **Pickle-ability of what you close over**, as above — including things that
  travel *back*, like a swap replacement.
- **`tracer.barrier()` counts on the host.** Every arrival crosses the socket and
  the host releases the round, so barriers behave as they do trusted, and a count
  no set of blocks can satisfy fails with the same `ValueError` the trusted path
  raises.
- **The two paths can drift.** Because dev servers run trusted (in-process) by
  default, a bug that only appears in the sandbox path can hide locally. When a remote failure
  makes no sense against a local reproduction, check which path the server used.

## Related

- [Sandbox internals](../developing/sandbox-internals.md) — protocol, message
  catalog, and the split interleaver.
- [Auth and Limits](auth-and-limits.md) — how `trusted` is granted, which actor
  classes fork, and what the untrusted path cannot do.
- [Request Lifecycle](request-lifecycle.md) — how a request reaches the model
  actor in the first place.
- [Model actor](../developing/model-actor.md) — the actor that hosts the model
  and runs the timeout/cancel race around your block.
- [Error messages](../reference/error-messages.md) — what a user sees, mapped
  back to these mechanisms.
