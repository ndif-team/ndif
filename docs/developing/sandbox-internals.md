---
title: Sandbox Internals
one_liner: How a request's traced block runs in a separate runner process while the model stays on the host, with nnsight's interleaver split across a Unix socket and the activations shared as GPU memory.
tags: [internals, dev, sandbox, ray]
related: [docs/concepts/sandbox-execution.md, docs/developing/model-actor.md, docs/developing/nnsight-integration.md, docs/concepts/request-lifecycle.md, docs/reference/error-messages.md]
sources: [src/ndif/services/ray/sandbox/wire.py, src/ndif/services/ray/sandbox/share.py, src/ndif/services/ray/sandbox/messages.py, src/ndif/services/ray/sandbox/autograd.py, src/ndif/services/ray/sandbox/driver.py, src/ndif/services/ray/sandbox/controls.py, src/ndif/services/ray/sandbox/host.py, src/ndif/services/ray/sandbox/model.py, src/ndif/services/ray/sandbox/runner.py, src/ndif/services/ray/sandbox/worker.py, src/ndif/services/ray/sandbox/adapters.py, src/ndif/services/ray/sandbox/meta.py, src/ndif/services/ray/sandbox/execute.py, src/ndif/services/ray/deployments/modeling/base.py, src/ndif/services/ray/sandbox/egress.py]
---

# Sandbox Internals

## What this covers

`src/ndif/services/ray/sandbox/` — the modules that run a request's traced block
(arbitrary user Python) in a separate runner process while the model it
interleaves with stays on the actor's GPUs. **It is process separation, not a
security boundary** — see [What the separation is](#what-the-separation-is).

Three facts frame the design: **the model never moves** (weights load in the
actor and stay there — `src/ndif/services/ray/deployments/modeling/base.py`
`BaseModelDeployment.load_from_disk`), **the block and the forward pass are
interleaved**, taking strict turns — locally a greenlet switch, here a process
boundary that must not change the semantics — and **activations are shared, not
copied**: a tensor the block reads is the forward's own GPU memory, opened in
the runner.

The modules, by layer:

| Layer | Module | Holds |
|---|---|---|
| socket | `wire.py` | `Link`: frames, the pickler that finds tensors, the table of tensors that crossed, receive by type |
| memory | `share.py` | exporting one tensor's GPU memory and opening it in another process |
| messages | `messages.py` | one class per message and per control request |
| gradients | `autograd.py` | each process's half of the graph, `RunnerGraph` and `HostGraph` |
| host | `driver.py` | the request loop, the run loop, one `MediatorProxy` per worker |
| host | `controls.py` | the handler for each control request |
| runner | `worker.py` | `IPCInterleaver`, the worker's side of the loop |
| runner | `adapters.py` | replacements for nnsight's and torch's methods, and `install` |
| runner | `meta.py` | the weightless model and the unpickler |
| runner | `execute.py` | running one request |

`driver.py` knows nothing of Ray or requests, so a test can be a host. `model.py`,
`host.py` and `runner.py` run the sandbox itself:
`src/ndif/services/ray/sandbox/model.py` `SandboxModelDeployment` is the
**actor** side (the runner pool, the request lifecycle, and error reporting),
`host.py` spawns runners, and `runner.py` is the runner process.

This page assumes nnsight's interleaver (`Mediator`, `Event`, park/switch,
occurrence tagging). `src/ndif/services/ray/sandbox/ARCHITECTURE.md` is
authoritative for the *why*, and `src/ndif/services/ray/sandbox/messages.py` for
what each message carries; this page adds the request-level context and the
lifecycle.

## The first branch: trusted vs untrusted

`_runs_in_process` (`src/ndif/services/ray/sandbox/model.py`) decides whether the
sandbox runs at all, from the request's format, `BackendRequestModel.trusted`
(`src/ndif/common/schema/request.py`; `"trusted" in request.tags`) and
`ALLOW_TRUSTED_PICKLE` (`NDIF_ALLOW_TRUSTED_PICKLE`, default `1`):

| Request | Path | Where it runs |
|---|---|---|
| `format="program_ir"`, any tags | `SandboxModelDeployment.execute` defers to `BaseModelDeployment.execute`, which verifies it first (`prepare_program_block`) | in the model actor process — no runner, no socket, CPU models included |
| pickled trace, `trusted`, `ALLOW_TRUSTED_PICKLE` | `SandboxModelDeployment.execute` defers to `BaseModelDeployment.execute` | in the model actor process, next to the weights — no runner, no socket |
| any other pickled trace | `execute` calls `SandboxModelDeployment.run_in_runner` | in a separate runner process |

`SandboxModelDeployment.execution_scope` forks the same way: in-process reuses the base's
stdout/stderr capture, a runner gets a `nullcontext` because its output arrives as
`Print` messages. How the tags are stamped (the key's user_tags plus its user's
with auth on; client-supplied tags honored and unspecified ones defaulting to `{"trusted"}`
with auth off) lives in [Auth and limits](../concepts/auth-and-limits.md).

> **Gotcha:** a plain local `just up` has no Postgres, so a request is trusted by
> default and the sandbox path doesn't run. Send `tags: []` in the request to
> force it — no Postgres needed. The design intent is that both paths produce the
> same results for the same request, which is why the sandbox reuses nnsight's own
> `Mediator.handle`, `Batcher` and `Cache` rather than reimplementing them;
> [What the untrusted path cannot do](#what-the-untrusted-path-cannot-do) lists
> where it does not.

## Which actor runs it

The sandbox exists only where `SandboxModelActor` is the deployed class. The
controller's built-in default is the in-process `ModelActor`; the compose stack sets
`NDIF_DEFAULT_MODEL_ACTOR_CLASS=ndif.services.ray.sandbox.model.SandboxModelActor`,
and there is no tensor-parallel equivalent: `TPModelActor` runs every request
in process. The model also has to be on a GPU: `run_in_runner` raises
`UntrustedOnCPUError` (`src/ndif/common/errors.py`) for one that is not. The
full selection order is in
[Adding a model actor](adding-a-model-actor.md#selecting-your-actor).

## Transport

`src/ndif/services/ray/sandbox/wire.py` `Link` is one end of the socket. A
message is one pickle behind an 8-byte length (`send_frame`/`recv_frame`;
`recvn` raises `ConnectionError` on a half-read, which is what a killed runner
looks like). `Link.receive` takes messages by type: the caller names the ones
it is waiting for, a message that can arrive at any point is handed to its
handler in `always` wherever that end is waiting, and anything else raises
`ProtocolError` naming what arrived and what was expected.

### Tensors

A tensor does not cross as bytes. The link's pickler is handed every object in
a message, at any depth, and replaces each tensor with a description
(`Link.describe`): an id, the layout, and where the memory is. The other end
builds a tensor over the same memory (`Link.rebuild`). No message describes its
own tensors and nothing walks a value to find them.

| The tensor | What the other end gets |
|---|---|
| on a GPU, dense, not empty | a tensor over the same memory |
| over the other end's own memory | the original tensor if it is the one that was sent, else a view over its storage |
| stored where a parameter or buffer of the model is | a tensor over a clone |
| anything else | a copy; one from the runner on the CPU is moved to the model's device (`Link.home`) |

Each end keeps a table. `Link.mine` holds this process's tensors that the
other end has open, so their memory stays until the other end lets go.
`Link.theirs` holds the tensors built over the other end's memory. When the
last tensor over a piece of that memory is dropped, a finalizer appends its id
to `Link.dropped`, and `Link.send` puts the queue on the next message. The
finalizer does nothing else, because it can run at any point, during a send
included. `Link.close` empties `mine`.

`Link.send` synchronizes every GPU the link shares memory on before it writes,
so the kernels this process queued on a shared tensor have finished before the
other process acts on the message.

### Sharing the memory

`src/ndif/services/ray/sandbox/share.py` calls the CUDA driver through `ctypes`.
`export` asks which driver allocation a storage sits in and for a handle to it,
and returns `(card, handle, offset, size)`. `Opened.storage` opens the
allocation in the receiving process, once for every tensor in it, and has torch
build a storage over the piece; the allocation is closed when the last such
storage goes. Nothing is counted across the two processes, which is why a
killed runner leaves nothing behind on the host.

CUDA shares whole allocations, and PyTorch places many tensors in each, so a
runner can reach whatever else is in an allocation it was handed part of. See
[What the separation is](#what-the-separation-is).

Memory from `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` cannot be shared
this way: `export` raises. A model actor runs with `max_split_size_mb:64`,
and `RUNNER_ENV` does not pass the variable to a runner.

## Message catalog

Each message is a class in `src/ndif/services/ray/sandbox/messages.py`, whose
docstrings say what the fields carry. This table maps each to the code on both
ends.

| Message | Dir | Sent by | Handled by |
|---|---|---|---|
| `Payload` | h→r | `SandboxModelDeployment.run_in_runner` | `Runner.handle` → `execute.run` |
| `Resume` | h→r | `MediatorProxy.switch` | `IPCInterleaver.pump` |
| `Reply` | h→r | `MediatorProxy.settle_control`, `release` | `IPCInterleaver.pump` |
| `Throw` (a `Dangling` kind) | h→r | `SandboxDriver.check_dangling` | `IPCInterleaver.throw` |
| `CacheHit` | h→r | `ShippingCache._record` | `IPCInterleaver.record`, wherever the runner is waiting |
| `Done` | h→r | `SandboxDriver.interleave` | ends `pump` |
| `GradRequest` | h→r | `FromRunner.backward` | `RunnerGraph.answer`, wherever the runner is waiting |
| `Interleave` | r→h | `IPCEnvoy.interleave` | `SandboxDriver.interleave` |
| `Park` | r→h | `pump` | `MediatorProxy.resume` → `adopt` |
| `Stop` | r→h | `pump` on `tracer.stop()` | `MediatorProxy.resume` raises `EarlyStopException` |
| `Print` | r→h | `Writer.write` (runner.py) | the host link's `always` → `Status.LOG` |
| `End` | r→h | `execute.run` | `pump` returns the blob |
| `Failed` | r→h | `execute.run` | the host link's `always` raises `RunnerError` |
| `GradReply` | r→h | `RunnerGraph.answer` | `FromRunner.backward` |

A `Park` carries where a worker waits next: nnsight's `Pending` for a model
location (`Event.VALUE`/`SWAP`/`SKIP`) or a barrier (`Event.BARRIER`), a control
request, or `None` when the worker has finished. A `Pending` crosses with the
worker's `tracer.iter` pin in its `iteration` field — the host owns the `.i{n}`
occurrence tag.

Every message travels in an envelope with the ids the sender has dropped and
the tensors whose gradient state the host has to learn of
(`RunnerGraph.changed`).

A control request asks the host for something only it can do. It is a subclass of
`Control`, it is answered by its handler in
`src/ndif/services/ray/sandbox/controls.py`, and the answer goes back in a
`Reply`:

| Request | Parked by | Handler |
|---|---|---|
| `Source` | `ipc_module_source`, `ipc_recursive_source` | `source` |
| `Call` | `IPCEnvoy.__call__` | `call` |
| `Devices` | `ipc_devices` | `devices` |
| `Observe` | `ipc_cache` | `observe`, which attaches a `ShippingCache` |
| `Backward` | `adapters.run_backward` | `backward` |

`MediatorProxy.settle_control` looks the request's type up in `HANDLERS` and
answers until the worker parks on a location, so `handle` never sees one. A new
kind of request is a class in `messages.py`, a handler registered with `@control`,
and the park in the runner.

Between two traces of a session the block runs with no worker to park. `Call`,
`Devices` and `Backward` are then sent as messages of their own
(`IPCInterleaver.ask` picks between the two), and `SandboxDriver.pump` answers
each with a `Reply`, calling the same handler with no proxy.

## Lifecycle

### Spawn and the pool

`spawn` (`src/ndif/services/ray/sandbox/host.py`) picks `/tmp/sbx-<12 hex>.sock`,
builds the runner's environment from the `RUNNER_ENV` allowlist via `runner_env`,
prepends the repo root to `PYTHONPATH`, sets `PYTHONHASHSEED=0` and
`TOKENIZERS_PARALLELISM=false` (a tokenizers thread pool does not survive the
template's fork), launches
`ndif.services.ray.sandbox.runner` with the socket path, its own pid,
the mode (`runner` or `template`) and — when the pool has one — the model key,
then polls until the socket accepts (`wait_for`, 30s), raising if the process
dies first. The runner's stderr is never discarded: it is the only report of a
request the runner could not finish.

A pool does not `spawn` its runners. Its first refill starts a `Template`: a
process launched by `spawn` in `template` mode, which does the start-up every
runner needs (imports, `adapters.install`, the meta model; ~4s) and then forks a
runner per `Template.fork`, ready in ~30ms. Forks share the template's memory:
~125 MB each against ~580 MB for a runner started from nothing (Llama-3.1-8B,
PSS). The template answers `fork <path>` and `kill <pid>` on its socket
(`runner.serve_template`); it is the runners' parent, so it is also what kills
them, and it reaps them only between commands, so a pid it is told to kill can
never be one the system has reused. A forked runner reseeds `random`, torch and
numpy (`runner.reseed`), or every runner would draw the template's numbers.

A child forked after its parent opened the GPU driver cannot use CUDA, so a
template whose meta-model build opened it (a model's own code can) exits, and
the pool falls back to `spawn` for every runner. A template that dies later is
replaced by the next refill.

`Pool` keeps up to `size` runners pre-warmed on background threads (`refill`) so a
request doesn't pay interpreter + nnsight import + meta-model build; `acquire`
takes a warm one (making one inline after 30s if none is ready) and tops the pool
back up. **There is no release-back-to-pool** — the caller owns the process and
must `stop()` it. `Sandbox.stop` SIGKILLs the runner and returns without waiting:
the exit takes ~150ms (the CUDA context's teardown) and the actor stops a
request's runner before it answers the request. `Sandbox.wait` is for the one
caller that needs the exit to have happened: `run_in_runner`, when a request
ended without the runner's `End` or `Failed` (see
[Termination](#termination)). `size` defaults to
`NDIF_SANDBOX_POOL_SIZE` (7, `src/ndif/services/ray/sandbox/model.py`
`DEFAULT_POOL_SIZE`).

A replica parked on the CPU (WARM) has no pool.
`SandboxModelDeployment.to_cache` closes it, which ends the waiting runners and
the template, and `from_cache` opens a new one before the weights move back, so
its runners start while they move. A closed pool raises from `acquire`.

The default was sized for runners started from nothing: refills run
concurrently, so a pool keeps up only if `size` is at least start-up / request
time (~6 then). With forks a smaller pool keeps up, unless CUDA is preloaded.

`NDIF_SANDBOX_PRELOAD_CUDA` makes each runner start CUDA before it binds its
socket (`runner.preload_cuda`), which takes ~0.45s off every request (A100) and
holds ~0.5 GB per waiting runner on the model's first card. The runner has to
be told which that is, because it sees every card the actor sees: the actor
passes it to the pool (`SandboxModelDeployment.open_pool`), and `host.spawn` hands it to
the runner, which makes it its current card. A model on several cards has CUDA
started on the first only; a value arriving from another card starts it there,
in the request, since the runner needs a CUDA context on every card it is
handed memory from (~0.5 GB each). It is off by default for that memory. A runner that cannot
start CUDA early, because that card is full, reports it and serves anyway. With it on, the rate at which new
runners start CUDA limits throughput: 30 back-to-back small requests through a
pool of 7 ran at 2.5 per second, against 1.5 with it off, where each request
starts CUDA itself.

> **Gotcha:** a warm thread that fails to spawn is silent. `refill`'s `warm()` only
> decrements the counter in its `finally`; the exception dies with the thread and
> lands in the Ray worker's `.err` file, never the actor's log. The visible symptom
> is `acquire` waiting its full 30s and then spawning inline.

### A confined runner

Where the actor's environment sets `NDIF_SANDBOX_EGRESS` (the egress proxy's
URL), a `Pool` opens an `egress.Door`, and `spawn` puts
`src/ndif/services/ray/sandbox/egress.py` in front of every runner's command,
the template's included. The script moves the process into a network namespace
that holds only loopback (`leave_network`), forks a child that passes
connections on `127.0.0.1:3128` to the door (`tunnel`), and replaces itself
with the command it was given. The door is a Unix socket in the actor, which
passes each connection to the proxy and adds the proxy's certificate authority
to the bundle runners are told to trust. A template's forks are in its
namespace and share its tunnel. The module's docstring has the reason for each
step.

A confined runner's start-up goes through the door as well: building the meta
model asks the Hub (`meta.load_meta_model`), so the proxy has to be up when a
model's runners start. A runner that cannot create the namespace exits before
it runs anything, and `spawn` raises.

What a block may reach is the proxy's policy
(`docker/egress/allowlist.py`), not anything in this package:
[Configuration](../operating/configuration.md#confining-untrusted-code-to-an-egress-proxy).

### The runner process

A runner process (`src/ndif/services/ray/sandbox/runner.py`) is started with
the socket path and the model key. It calls `build` once, which calls
`adapters.install` (see [below](#persistent-ids-and-the-meta-model)), then
`meta.load_meta_model(model_key)`, then `gc.freeze()`, so a collection during a
request does not walk everything the build imported (~90 ms). All of it runs
**before binding**, so a host that can connect is a host whose runner is warm. A forked runner does not build: it
inherited both from its template.
A failed build is printed to
stderr and ignored: the map is an optimization, and without it ids resolve to
`None`. A runner's `__main__` first calls `die_with_parent`, a daemon thread that polls
`getppid` once a second and `os._exit(1)`s once it no longer matches the parent
pid `spawn` passed in — the actor was SIGKILLed (eviction, or an
unrecoverable-CUDA restart) and no Python cleanup ran. A forked runner watches
its template the same way. A template makes the same check between commands
in `serve_template` and starts no thread, so that it has one thread when it
forks. The pid is passed rather than read at start-up
because the imports come first: a parent that died during them had already been
replaced by init, which the runner then watched forever. It polls rather than
using `PR_SET_PDEATHSIG` because that signal fires when the parent *thread*
exits, and runners are spawned from short-lived threads.

`Runner.serve` accepts a connection, handles the exchange, and loops forever; a
failing exchange goes to stderr without killing the loop. `Runner.handle`
receives the payload (a connection that closes first is `spawn`'s readiness
probe), starts the request's gradient graph (`adapters.serve`), redirects stdout
*and* stderr to separate `Writer`s (one `Print`
per complete line; stderr because `warnings.warn` goes there), and calls
`execute.run`.

`src/ndif/services/ray/sandbox/execute.py` `run` applies the request's env
(`set_env`), deserializes with `BackendRequestModel.deserialize`, passing
`IPCCloudUnpickler` with the request's link bound, runs the block
through the in-process path's own `execute_traced_block` (same autocast bracket,
same save collection), and `torch.save`s the saved values with the shared
`src/ndif/services/ray/deployments/modeling/util.py` `cpu_pickle_module` — so the
host uploads the bytes as-is. Tracebacks don't survive serialization, so an
exception is **formatted here** (preferring the worker's `__intervention_tb__`)
and shipped as text with the terminal exception's class name.

### Persistent ids and the meta model

`IPCCloudUnpickler.persistent_load` (`src/ndif/services/ray/sandbox/meta.py`)
resolves the payload's persistent ids in three steps: `"Interleaver"` becomes the
request's one `IPCInterleaver`, bound to its link and shared by every envoy
(checked first, so the meta model's own interleaver can't shadow it); anything in
`PERSISTENT_OBJECTS` (`Module:<path>`, `Tokenizer`, `Pipeline`, …) resolves to the
runner's **meta** object, which lets a block call `model.tokenizer(...)` without a
round trip; anything else resolves to `None` rather than raising.

`load_meta_model` builds the map once per runner process, or once per template, from
`Remotable.from_model_key(...)._remoteable_persistent_objects()` — the map the
in-process actor builds from its real model, so the keys line up. `set_env`
rebuilds it per request from the payload's `env`, because an env can reshape the
tree (a PEFT adapter prefixes every path with `base_model.model`). Both are
best-effort: a diverged tree degrades to ids resolving to `None`, since every
activation is asked of the host anyway — so `ArchitectureMismatchError` is raised
on the in-process path only.

`src/ndif/services/ray/sandbox/adapters.py` `install` applies process-wide
patches. Importing the module changes nothing; `runner.build` calls `install`,
and nothing on the host may: `Mediator.event` → `ipc_event` (park untagged);
`Barrier.__call__` → `ipc_barrier`; every callable on `IPCEnvoy` grafted onto
`Envoy` itself (the tracer's root is a model-wrapper subclass that *inherits*
`interleave`); `Envoy.source` → `ipc_module_source` and `SourceEnvoy.source` →
`ipc_recursive_source`; `InterleavingTracer.cache` → `ipc_cache`;
`Tensor.backward` → `ipc_backward` and `torch.autograd.backward` →
`ipc_autograd_backward` (see [Gradients](#gradients)); `torch.autograd.grad` →
`refuse_grad`; and `Tensor.register_hook` and `Tensor.retain_grad` → versions
that refuse a value read from the model (`refuse_on_reads`).

### The actor's seams

`SandboxModelDeployment` (`src/ndif/services/ray/sandbox/model.py`) overrides
only the seams of the `BaseModelDeployment.run` template, so the timeout/cancel
race, metrics, event logs and upload stay shared:

| Seam | Sandbox behavior |
|---|---|
| `execute` | trusted → base; else `run_in_runner(request)` |
| `execution_scope` | trusted → base capture; else `nullcontext` |
| `interrupt` | stop the runner, then the base `interrupt`, then wait for the execution thread to leave the model |
| `format_error` | `RunnerError` → its text verbatim, non-fatal; else base |
| `error_name` | `RunnerError` → its shipped `cause_type`; else base |
| `cleanup` | `discard_sandbox`, then base |
| `restart` | `discard_sandbox`, then base (the actor is about to be killed) |

`error_name` makes a user mistake count under the same telemetry `error_type`
sandboxed or not. `run_in_runner` closes the link in a `finally`, which is what
lets go of every tensor the runner was holding.

## The split interleaver

Each nnsight `Mediator` is cut in half at the model↔mediator seam:

| Mechanism | Runner half | Host half |
|---|---|---|
| block execution / parking | worker greenlet; patched `Mediator.event` parks untagged with the pin | `MediatorProxy.adopt` tags `.i{n}` |
| occurrence counting, pin relaxation | none (pin pushed back on every `Resume`) | inherited `Mediator.handle` on the proxy |
| forward hooks | `IPCInterleaver.instrument` is a no-op | the model's real `Interleaver` |
| batch scoping, input assembly | `batch_group` computed by the tracer, shipped | `Batcher` + `narrow`/`widen`, `SandboxDriver._assemble` |
| barriers | `ipc_barrier` parks every arrival | `SandboxDriver.barrier_arrival` counts and releases |
| `.source` / ad-hoc call / cache | `IPCSource`, `IPCEnvoy.__call__`, the real `Cache` | the handlers in `controls.py`: `source` + `serve_recursive_source`, `call`, `observe` |
| dangling workers | `IPCInterleaver.throw` | `check_dangling` sends `Throw` |

`MediatorProxy` (`src/ndif/services/ray/sandbox/driver.py`) **subclasses `Mediator`
and reuses `handle` unchanged** — matching, iteration and relaxation are stock
nnsight. It overrides `switch` (a greenlet hop becomes a `Resume`→`Park` exchange,
which `resume` carries out and `adopt` re-tags), `start` (only records the
interleaver — the worker's first park arrived in `Interleave`) and `alive` ("has a
pending park").

`IPCEnvoy.interleave` is the runner's entry into a model call: it prepends the
trace's edits, starts every worker so each parks on its first location, ships
`Interleave` with the raw per-invoke inputs, then hands the link to
`IPCInterleaver.pump` until `Done`. On the host, `SandboxDriver.interleave` builds
one proxy per park (`_build_proxies`, which answers their control requests), installs
them as the model interleaver's mediators, enters `request_dtype(dtype)` and the
interleaver, assembles the inputs (`_assemble`: trace-level kwargs win; host-built
tensors are moved by `_to_device`), runs `fn(...)` for real, serves the return
value at `"result"`, checks for dangling workers, and sends `Done`.

### One read and one swap

```mermaid
sequenceDiagram
  participant F as forward hook (host)
  participant P as MediatorProxy (host)
  participant U as pump (runner)
  participant W as worker (runner)
  Note over W,P: worker parked on Pending(VALUE, "model.h.0.output", pin)
  F->>P: handle("model.h.0.output", value)
  P->>P: tag matches ".i0" → narrow to batch_group
  P->>U: Resume(id, (narrowed,), pin): an id and a memory handle
  U->>W: switch(tensor over the same memory) → worker parks on Pending(SWAP, same loc, pin, new)
  U->>P: Park(id, Pending(SWAP, loc, pin, new)): new is the runner's memory
  P->>U: widen(value, group, new), then Resume → worker parks elsewhere
  P-->>F: possibly-edited value returns into the forward
```

A read costs one round trip and carries no values: the runner's tensor is over
the rows of the batch the host narrowed to. An in-place edit
(`output[:] = 0`) writes the forward's memory directly, whenever the block makes
it, and sends nothing. A swap's replacement is the runner's memory, which the
host opens and the forward goes on with. A location no worker is parked on
never crosses.

What the block gets back in a container is a new container: a block that puts
a different object into one it read (`kwargs["mask"] = None`) changes its own;
assigning the location (`layer.inputs = ...`) is a swap and does cross.

**The model's own tensors.** A served value can hold a tensor the model keeps
between requests: the third argument of the `F.layer_norm` call inside a norm
is the module's `weight` itself, and the input of BERT's position embedding is
a slice of the `position_ids` buffer. `kept_by`
(`src/ndif/services/ray/sandbox/controls.py`) collects the storage address of
every parameter and buffer, once per request, into `Link.kept`, and
`Link.describe` shares a clone of any tensor stored at one of them. The block's
edit lands on the clone and is lost, without an error. The comparison is by
storage, so a slice or a transpose of a weight is covered. A tensor a module
keeps as a plain attribute, not registered as a buffer, is not in the set.

### Host authority: occurrences, sources, barriers, caches

Everything that counts or decides lives on the host; the runner only parks. The
in-tree note's sections *Iteration authority*, *Source instrumentation* and
*Barrier authority* (`src/ndif/services/ray/sandbox/ARCHITECTURE.md`) give the
reasoning; the mechanics in brief:

- **Occurrences and `tracer.iter`.** The runner parks untagged with its pin
  (`ipc_event`); `MediatorProxy.adopt` tags with the pin when pinned, else with the
  occurrence the model reaches next (`Mediator.occurrence`); every `Resume` pushes
  the proxy's `iteration` back. The answer to a control request or a barrier park
  is a `Reply`, which carries no pin — those parks sent none, so the proxy's copy
  may be stale and the worker's own stands.
- **Control requests.** `MediatorProxy.settle_control` answers them before `handle`
  sees them, once per proxy before the forward and again after every `switch`.
  The `call` handler defers to the host `Envoy.__call__`, so `hook=False` spends no
  occurrence for the module or anything under it.
- **Recursive `.source`.** `ipc_recursive_source` arms the host with a `Source`
  request carrying the op path, then parks on `{path}.fn`. When the op fires,
  `serve_recursive_source` instruments the live callable host-side and serves a
  *description* (`{names, lines, source}`) or a `SourceNotAvailable` with the
  base wording, for the runner to raise; the callable never crosses. Arming that came
  with the initial parks is re-applied after `Interleaver.__enter__` clears
  `sourced`.
- **Barriers.** `ipc_barrier` parks every arrival (`Event.BARRIER`);
  `SandboxDriver.barrier_arrival` counts per barrier id and releases the round when
  full. Counting runner-side would release workers the host never hears about.
- **Caches.** `ipc_cache` builds an ordinary nnsight `Cache` in the runner and parks
  on `Observe`; the host attaches a `ShippingCache` whose `_record` sends `CacheHit`
  for every location the forward reaches, narrowed to the worker's rows.

## Gradients

Each process records its own operations, so the graph is in two halves, joined
at the ids of the tensors that crossed
(`src/ndif/services/ray/sandbox/autograd.py`; the module's docstring and the
in-tree note have the reasoning).

- **In the runner**, a read whose host tensor requires grad, and a read the
  block edited in place with something that requires grad, get a `Boundary`
  attached in place. A gradient that arrives there is the host's: the runner's
  pass stops and reports it. A read the block called `requires_grad_()` on is
  made a leaf on the host as well. `RunnerGraph.changed` finds both kinds of
  change on every send.
- **On the host**, a tensor that arrives with a graph behind it gets a
  `FromRunner` attached in place, whose backward asks the runner for the
  gradients on its side (`GradRequest` → `GradReply`).
- **A backward** (`adapters.run_backward`) runs the runner's half, then parks on
  `Backward`. The host runs one backward from the tensors named
  (`controls.backward`) and answers with what its leaves collected.
- **A backward block** runs in the runner as one more worker. `tensor.grad` in
  it parks on `grad.{id}`; `MediatorProxy.adopt` has the host hook that tensor
  (`HostGraph.watch`), and the hook serves the park.
- **At the end of a trace** both ends drop what the trace linked (`end_trace`).
  A later backward reaches earlier *reads*, and one that needs an earlier
  trace's *edit* raises `autograd.STALE`.

## Termination

| Path | Trigger | Mechanism |
|---|---|---|
| Normal | block finishes | forward returns → `Done` → `pump` returns → block ends → `End` with the saved-values blob → host uploads it |
| `tracer.stop()` | `EarlyStopException` in a worker | `pump` sends `Stop` and holds the stop; the proxy's `resume` raises `EarlyStopException` on the host, which nnsight's `Interleaver.handle` holds until the visit is finished (other workers parked there are still served) and `Interleaver.__exit__` swallows. The runner keeps answering until the host's `Done`, then raises the stop, which `IPCEnvoy.interleave` swallows |
| Dangling worker | worker still parked after the forward | `check_dangling` classifies the park as nnsight's `dangling_unwind` does and sends `Throw` with a `Dangling` kind: `OUT_OF_ORDER` raises `OutOfOrderError`, `ITER` warns that a `tracer.iter` loop outran the model, `BARRIER` raises the base `ValueError`. A fatal kind makes the runner report `Failed` and exit, so the `Throw` loop and the `Done` send tolerate `OSError` and let `pump` read the buffered `Failed` |
| Block error | any exception in the runner | formatted in `execute.run`, sent as `Failed`; the host link raises `RunnerError(text, cause_type)`; `format_error` returns the text, non-fatal; `error_name` records `cause_type` |
| Out of step | a message arrives that the receiver was not waiting for | `Link.receive` raises `ProtocolError` naming it |
| Runner dies | SIGKILL, a crash | the host's `recv` raises `ConnectionError`; `run_in_runner` closes the link, which drops what the runner held. A tensor of the runner's that the forward still uses stays readable until the host drops it |
| Host error | the forward raises on the host (a swapped value the next layer can't use, a widen that can't splice an edit) | the host's own exception propagates to the base `format_error` as itself; the runner's recv fails and its noise stays in the runner's stderr |
| Timeout / cancel | `BaseModelDeployment.run`'s race | `SandboxModelDeployment.interrupt` calls `Sandbox.stop` (SIGKILL, without waiting for the exit), then the base `interrupt`, which calls `src/ndif/services/ray/deployments/modeling/util.py` `kill_thread` to inject `SystemExit` into the recorded execution thread. The injection is asynchronous: it fires at that thread's next bytecode boundary, and the thread is the request's own (`run_on_own_thread`). The host thread's socket `recv` fails with `ConnectionError` once the runner is gone, and `interrupt` waits up to 5s for that thread to end, so the next request does not start on the model while it is still unwinding. That thread, in `run_in_runner`, waits for the runner to have exited (`Sandbox.wait`) before it closes the link: closing frees the tensors the two shared, and a killed runner can have kernels queued that write to them until its CUDA context is gone |
| Always | after every request | `cleanup` → `discard_sandbox` stops the request's runner; `restart` does the same before the actor is killed; `die_with_parent` covers a SIGKILLed actor |

The host's link handles `Print` throughout — `SandboxDriver.pump` puts it in the
link's `always`, which echoes the line as a `Status.LOG` response and keeps
reading — so a caller waiting for a specific reply never sees the user's stdout.

## What the separation is

**Process separation, not a security boundary.** What it provides:

- The block executes in a different OS process and reaches the actor's Python
  objects only through the message catalog — it has no handle on the actor's
  interleaver or `self.model`.
- The process is fresh per request (`Pool.acquire` hands out a runner that has
  never run user code; `cleanup` → `discard_sandbox` stops it), so compiled
  blocks, globals, imported-module state and leftover objects do not carry between
  requests.
- The environment is an allowlist, not a copy: `runner_env` passes through only the
  names in `RUNNER_ENV` (`src/ndif/services/ray/sandbox/host.py`) — loader and
  locale basics, `CUDA_VISIBLE_DEVICES`, cache locations, `OMP_NUM_THREADS`. So
  `HF_TOKEN`, `NDIF_INFLUX_TOKEN`, `NDIF_POSTGRES_URL` and object-store credentials
  are **not inherited**.

What it does not provide: most of what an OS-level sandbox would. The runner is a
`subprocess.Popen` child with the actor's uid, filesystem and GPUs, and no
seccomp, rlimits or filesystem jail, so what is reachable by those means (another
process's `/proc/<pid>/environ`, a token file in the HF cache) is not shown to be
out of reach. Its network is the host's too, the Ray client port included, unless
the deployment sets `NDIF_SANDBOX_EGRESS`: then its network namespace holds only
the way to the egress proxy ([a confined runner](#a-confined-runner)).

**The actor's GPU memory is not out of reach.** The runner is handed pieces of
the actor's allocations, and CUDA opens an allocation whole. PyTorch packs
tensors into shared allocations, so the runner can read and write anything that
sits beside a tensor it was given: other activations, and the model's weights.
Cloning a weight before sharing it keeps a block from editing one by accident;
it does not stop a block that goes looking.

## What the untrusted path cannot do

The runner holds a **meta** model — structure, no weights.

- **Weight reads** (`model.lm_head.weight`) resolve to the runner's meta parameter:
  it has a shape and no data, and arithmetic with it against real activations
  fails.
- **Weight writes** land on the meta copy and are a no-op on the host's model.
- **In-place edits of a weight or buffer inside a value the block read** land on
  a clone and are lost (see [One read and one swap](#one-read-and-one-swap)).
- **Gradients of the model's weights** are refused (`autograd.WEIGHT`), and a
  training loop over `model.parameters()` updates meta tensors.
- **A model on the CPU, or under tensor parallelism,** has no sandbox.
- **A tensor that is not on a GPU crosses as a copy**, so an in-place edit of it
  stays in the process that made it.
- **Backward passes** work, with these refused in the runner, each by a
  `NotImplementedError` that says so: `torch.autograd.grad`, `create_graph`,
  `inputs=`, a backward from several tensors, a backward inside a backward
  block, a backward block outside a trace, `register_hook` and `retain_grad()`
  on a value read from the model, a backward through an earlier trace's edit
  or through a module call made before a trace that has since ended
  (`autograd.STALE`), and a gradient that has to reach a read as it was before a
  later in-place edit of it (`autograd.EDITED`). Inside a backward block,
  `.grad` is served for tensors the model has.
- **Module calls between traces hold their arguments.** A tensor that requires
  grad, given to a module between two traces of a session, stays allocated in
  the runner until the next trace ends, backward or not. A loop of such calls
  with no trace in it grows by one argument per call; `torch.no_grad()` around
  calls that need no gradient avoids it.
- **`eproperty` write-back transforms don't fire.** A transform is bound onto the
  mediator in the runner, whose `handle` never runs.

Activation work — reads, swaps, in-place edits, `.source`, ad-hoc module calls,
caches, barriers, `tracer.iter`, `tracer.stop()` — is served by the host's own
nnsight machinery, which is what keeps it aligned with the in-process path.

## Gotchas

- **Both sides autocast.** The runner brackets the block and `SandboxDriver`
  brackets the forward it drives, each at the model's dtype (`request_dtype`).
  Without the host half the model's own arithmetic runs uncast and untrusted
  results diverge from trusted ones.
- **A tensor the host makes goes to the model's device itself.** `_to_device`
  covers what the batcher and tokenizer build on the host, which never crosses
  the socket. A shared tensor is on the card its owner put it on.
- **A slow first request per runner is CUDA starting.** A runner opens a CUDA
  context on each card it is handed memory from, ~0.45 s each, unless
  `NDIF_SANDBOX_PRELOAD_CUDA` started the first one early.

## Related

[Sandbox execution](../concepts/sandbox-execution.md) is the mental-model version
of this page. [Model actor](model-actor.md) covers `BaseModelDeployment` and its
`run` template; [nnsight integration](nnsight-integration.md) serialization and the
client contract; [Request lifecycle](../concepts/request-lifecycle.md) how a
request reaches `execute`; [Error messages](../reference/error-messages.md) what
`RunnerError` / `OutOfOrderError` mean.
