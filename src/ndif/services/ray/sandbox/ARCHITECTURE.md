# The process sandbox

Runs a request's **user intervention code** in a separate process from the
**model**, driving the two in lockstep over a Unix socket. The model stays in
the actor (weights never move). Only the traced block, the arbitrary Python a
user wrote inside `with model.trace(...)`, is shipped to a runner process and
executed there. The activations the block reads and edits are not copied to it:
the two processes share them as GPU memory.

> **Isolation caveat.** The runner is a separate OS process with almost no
> hardening (no seccomp, rlimits, or filesystem jail). Its network is the
> exception: where the deployment sets `NDIF_SANDBOX_EGRESS`, a runner starts in
> a network namespace of its own and reaches only an egress proxy
> ([`egress.py`](egress.py)). And the memory it shares with the actor is not
> limited to the tensors it was handed: CUDA shares a whole allocation, and
> PyTorch puts many tensors in each, so a runner can read and write whatever
> else sits in an allocation it was given part of, the model's weights
> included. See [Shared memory](#shared-memory).

---

## Why

In a normal NDIF model actor ([`deployments/modeling/base.py`](../deployments/modeling/base.py)),
the deserialized traced block runs **in the actor process**, right next to the
loaded weights. That block is untrusted user Python. The sandbox moves that
execution out of the actor process while keeping the model where it is.

The hard part is that the block and the forward pass are **interleaved**: nnsight
lets user code read and edit a model's intermediate activations as the model runs
(`hidden = model.layer.output`, `model.layer.output = ...`). So the two can't run
independently: they take strict turns. The sandbox reproduces that turn-taking
across a process boundary.

---

## The pieces

| File | Role |
|------|------|
| [`wire.py`](wire.py) | `Link`, one end of the socket: frames, one pickler that finds the tensors in a message, the table of tensors that have crossed, and receiving by type. |
| [`share.py`](share.py) | Sharing one tensor's GPU memory with another process: `export` names it, `Opened.storage` opens it. |
| [`messages.py`](messages.py) | The vocabulary: one class per message and per control request. Both ends import it. |
| [`autograd.py`](autograd.py) | Gradients across the socket: each process's half of the graph, joined where tensors cross. |
| [`model.py`](model.py) | `SandboxModelDeployment`, the actor. Loads the model (base class), owns the runner pool, and turns a runner failure into a client-facing error. Thin: it acquires a runner and hands a link to a driver. |
| [`host.py`](host.py) | Host-side plumbing: `spawn` a runner, the `Template` a pool forks its runners from, `Pool` that pre-warms runners and hands out a **fresh one per request** (stopped when done), and the `Sandbox` handle. |
| [`egress.py`](egress.py) | A confined runner's network. Run as a script in front of the runner's command, it leaves the network (`leave_network`), opens the tunnel to the actor's `Door`, and becomes the runner. `Door` is the actor's end, which passes connections to the egress proxy and holds the certificates runners trust. |
| [`driver.py`](driver.py) | `SandboxDriver`, the **host side** of a request: the request loop, the interleaved run, and a `MediatorProxy` per worker. Knows nothing of Ray, requests or actors, so a test can be a host. |
| [`controls.py`](controls.py) | The host's handler for each control request (`.source`, `.device`, an ad-hoc module call, `tracer.cache()`, a backward pass), in a table keyed by the request's type. |
| [`runner.py`](runner.py) | The runner process (`python -m sandbox.runner <socket> <parent pid> runner\|template [model_key]`). Accepts a connection, receives the payload, and calls `execute.run`. Building one calls `adapters.install`, **in the runner, never on the host**. In `template` mode it builds once and forks runners (`serve_template`). |
| [`execute.py`](execute.py) | Runs one request **inside the runner**: deserialize the tracer, execute the block, send back what it saved or its traceback. |
| [`worker.py`](worker.py) | `IPCInterleaver`, the **worker side** of the interleaver: the loop the host drives. |
| [`adapters.py`](adapters.py) | The replacements for the nnsight and torch methods that assume the model is local (patched `Mediator.event`, `IPCEnvoy`, `.source`, `.device`, `tracer.cache()`, barriers, backward passes), and `install`, which applies them. |
| [`meta.py`](meta.py) | The runner's weightless model and the unpickler that resolves a request's ids against it. |

```
        ┌──────────────── model actor process (host) ─────────────────┐
        │  SandboxModelDeployment                                      │
        │    • model + weights on GPU                                  │
        │    • self.model.interleaver  ← real PyTorch hooks            │
        │    • MediatorProxy per worker  (parent side)                 │
        └───────────────▲───────────────────────┬─────────────────────┘
                        │  Unix socket (wire.py, messages.py)
                        │  Resume / Park / Throw / Done / Interleave / …
                        │  tensors: an id and where the memory is
        ┌───────────────┴───────────────────────▼─────────────────────┐
        │  runner process (meta model, no weights)                     │
        │    • execute.run: deserialize + execute the traced block     │
        │    • IPCInterleaver + worker greenlets  (worker side)        │
        └──────────────────────────────────────────────────────────────┘
                 both map the same GPU memory for a shared tensor
```

---

## A request, end to end

1. **Dispatch.** `run()` is inherited from `BaseModelDeployment`: a **template**
   that responds `RUNNING`, drives `execute()` on a thread of its own **raced against
   the execution timeout and a cancel signal** (`kill_switch`), emits
   metrics/event logs, and does `cleanup`/`restart` plus the `COMPLETED`/`ERROR`
   responses. The sandbox overrides only the hooks that differ:
   - `execute(request)`, the worker-thread body: if `_runs_in_process(request)`
     (`request.is_program`, or `request.trusted` when `NDIF_ALLOW_TRUSTED_PICKLE`
     is enabled) it defers to the base (in-process, no sandbox); otherwise it
     drives a fresh runner (below).
   - `interrupt` (also `stop()` the runner), `format_error` (`RunnerError` → its
     pre-formatted text), `error_name` (`RunnerError` → the terminal exception's
     class name it carries, so telemetry records the real type on both paths,
     #280), `cleanup` (discard the runner too), `execution_scope`
     (base stdout/stderr capture when `_runs_in_process(request)` holds; nothing
     for a runner, which sends `Print` messages).

   On timeout/cancel the template calls `interrupt()`, which stops the runner
   (closing the socket unblocks the host thread parked on `recv`) and then has
   the base inject `SystemExit` into that thread (`kill_thread`), which stops a
   host thread busy driving the forward between messages. The injection lands
   at the thread's next bytecode boundary, which can come after the unblocked
   thread has finished the request. So `execute()` runs on a thread created for
   the request (`run_on_own_thread` in `modeling/util.py`): on a pooled thread
   the late exception would fire in the next request's work and wedge the
   replica (#284); on its own thread it reaches this request or nothing.

2. **Ship the payload.** `run_in_runner` refuses a model that is not on a GPU
   (`UntrustedOnCPUError`), acquires a warm runner from the `Pool`, opens a
   `Link` to it, and sends a `Payload`: the serialized tracer blob, plus the few
   things the runner cannot ask a loaded model for (`compress`, `dtype`, `env`).
   That's the whole handoff; there's no bootstrap closure.

3. **Runner executes.** The runner's `handle` receives the `Payload` and calls
   `execute.run`, which:
   - Deserializes the tracer with `IPCCloudUnpickler`. Persistent ids resolve
     specially here: the **interleaver** → one `IPCInterleaver` bound to this link,
     shared by every envoy;
     the **model, its modules and its tokenizer** → the runner's own *meta* build
     (structure, no weights), registered by `load_meta_model` at startup and
     re-registered per request by `set_env` when the request's env reshapes the
     tree; anything unknown → `None`. The weights live on the host and are never
     touched here.
   - Runs `tracer.execute(...)`. The block runs as a set of greenlet **workers**.
     Whenever the block calls the model, it hits `IPCEnvoy.interleave`.

4. **Interleave.** `IPCEnvoy.interleave` starts the workers (each parks on its first
   activation request), ships one **initial park per worker** in an `Interleave`
   message, and then **pumps** the link. On the host, `interleave` builds one
   `MediatorProxy` per park (in `driver.py`), installs them as the model
   interleaver's mediators,
   and runs the real forward pass. As the model reaches each location, the proxies
   drive their workers over the socket (details below).

5. **Result + saved values.** When the forward pass returns, the host ships the
   result back (`Done`) and the runner's `interleave` returns it to `tracer.execute`.
   `execute.run` then collects the block's `nnsight.save()`-marked locals, `torch.save`s
   them (CPU-relocated), and sends the **bytes** in `End`.

6. **Upload.** The host uploads those bytes as-is via `upload_bytes` (object store),
   and responds `COMPLETED` with a presigned URL the client downloads, identical to
   the non-sandbox path, minus a pickle round-trip.

---

## Shared memory

A tensor in a message does not cross as bytes. `Link` pickles every message with
one pickler (`wire.Pickler`), which is handed each object in the message at any
depth and sends, in place of a tensor, where the tensor's memory is
(`Link.describe`). The other end builds a tensor over the same memory
(`Link.rebuild`). No message has a field that describes a tensor, and nothing
walks a value to find them.

So a value the block reads **is** the forward's tensor:

- An in-place edit (`model.layer.output[:] = 0`) is made on the host's memory
  at that moment, whenever the block makes it. Nothing is detected, compared or
  sent back.
- A tensor the block gives the model (a swap, a module call's argument) is used
  by the forward where the runner allocated it.
- A tensor that came from the other end goes back as its id, and arrives as the
  original object. A swap that re-packs a tuple it read hands the forward its
  own tensors.

### What crosses, by tensor

| The tensor | What the other end gets |
|---|---|
| on a GPU, dense, not empty | a tensor over the same memory |
| over the other end's own memory (the one it sent, or a view of it) | that tensor, or a view over its storage |
| stored where one of the model's parameters or buffers is | a tensor over a **clone** of it |
| anything else (on the CPU, sparse, empty, a subclass other than `Parameter`) | a copy |

**The model's own tensors are never shared.** A value a block reads can hold a
module's `weight` itself: the third argument of the `F.layer_norm` call inside
a norm is one. An edit of it would stay in the model after the request. The
host puts the storage address of every parameter and buffer in `Link.kept`
(`controls.kept_by`, collected per request), and `describe` clones a tensor
stored at one of them before it shares it. The block's edit lands on the clone
and is lost, with no error. The comparison is by storage, so a slice or a
transpose of a weight is covered. A tensor a module keeps as a plain attribute,
not registered as a buffer, is not in the set.

**A copy is one-way.** An edit of it stays in the process that made it. A copy
that arrives on the host's CPU is moved to the model's device (`Link.home`),
so a replacement the block built on the CPU can be used by the forward.

### The table

Each tensor that crosses gets an id, and each end of a link keeps a table of
them:

- `mine`: tensors of this process whose memory the other end has open. This
  end keeps each one, and so its memory, until the other end says it has
  dropped it.
- `theirs`: tensors this end built over the other end's memory.

When the last tensor over a piece of the other end's memory is dropped, a
finalizer queues its id (`Link.dropped`), and the queue rides on that end's next
message. The finalizer can run at any point, during a send included, so it only
appends to the queue. The host therefore holds an activation exactly as long as
the block can still use it, which is what the trusted path does too.

The table belongs to the link, not to the process. Closing the link empties
`mine`.

### How the memory is shared

[`share.py`](share.py) calls the CUDA driver directly. `export` asks the driver
which allocation a storage sits in and for a handle to it, and what crosses is
`(card, handle, offset, size)`. `Opened.storage` opens the allocation in the
receiving process, once for all the tensors in it, and builds a storage over
the piece. It is not `torch.multiprocessing`, whose sharing counts references
across the two processes in a file both must update: a killed process never
does, and the sender then keeps the memory for as long as it lives.

Three things follow from sharing GPU memory:

- **Each end synchronizes its GPUs before every message** (`Link.send`). A
  kernel one process has queued on a shared tensor has to finish before the
  other acts on it.
- **CUDA shares a whole allocation.** PyTorch takes memory from the driver in
  large blocks and places many tensors in each, so a process that opens one
  can reach everything else in the block. That is the exposure in the caveat
  at the top, and it is accepted.
- **`PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` cannot be set** for the
  actor or the runner: memory from it cannot be shared by handle, and `export`
  fails. A model actor runs with `max_split_size_mb:64`, and `host.RUNNER_ENV`
  does not pass the setting on.

A model spread over several GPUs of one process shares on each: a runner opens
a CUDA context on every card it is handed memory from.

### A runner that dies

A runner is killed with SIGKILL at the end of every request, and on a timeout
or a cancel. The host's tensors are its own, so it loses nothing: it closes the
link, which drops what the runner was holding. A tensor of the runner's that the
forward is still using stays readable until the host drops it, and its memory
goes back to the system when the host does.

**When the host frees what it shared depends on how the request ended.** A
runner synchronizes its GPUs before every message, so one that has sent `End`
or `Failed` has no work outstanding on the host's tensors, and the host closes
the link at once. A request that ended any other way (a timeout, a cancel, a
runner that died, a failure on the host) can leave kernels queued in the runner
that write to those tensors, and they stop only when the runner's CUDA context
is torn down, which is part of its exit. So `run_in_runner` kills the runner
and waits for it to be gone (`Sandbox.wait`, 160 to 260 ms on A100s, bounded
at `model.RUNNER_EXIT_SECONDS`) before it closes the link. Without the wait, a
late write could land in memory the next request had been given.

---

## Interleaving: the split interleaver

This is the core. In stock nnsight ([`nnsight/.../interleaver.py`](../../../../../nnsight/src/nnsight/intervention/interleaver.py)),
one `Interleaver` owns PyTorch hooks and a list of `Mediator`s. Each mediator runs
one block of intervention code in a **greenlet** (the "worker"). The worker runs
until it needs a value, then **parks** on a location; the model runs until it
reaches that location, hands the value over, and the worker resumes, possibly
editing the value on the way back. Worker and model take strict turns on one
thread, coordinated by greenlet switches.

The sandbox splits each `Mediator` **across the socket**:

- The **worker greenlet stays in the runner.** Only the model is remote, so the
  socket boundary sits at the model↔mediator seam.
- The **parent side moves to the host** as `MediatorProxy`, one per worker. The
  proxy owns the occurrence counter, the `tracer.iter` pin, and the read/swap
  matching, and drives its worker over the socket instead of by greenlet switch.

Crucially, **`MediatorProxy` subclasses `Mediator` and reuses its `handle`
unchanged.** All the intricate matching/iteration/relaxation logic is the real
nnsight code. The proxy only overrides the two things that touch the boundary:

- `adopt` resolves the occurrence on each park the worker sends, into the
  `Pending(event, provider, iteration, value)` shape `handle` expects.
- `switch` turns a greenlet hop into a `Resume`→`Park` exchange over the link
  (`resume`, the one place an exchange is spelled out).

### The exchange

```
host: forward pass reaches location L, value V
        Interleaver.handle(L, V)  →  for each proxy: proxy.handle(L, V)   [real Mediator.handle]
            if this worker is parked on L at this occurrence:
                proxy.switch(V)  ──Resume(id, V, pin)──▶  runner: worker.switch(V)
                                                              worker reads V, maybe edits it, parks again
                     proxy.adopt(park) ◀──Park(id, park)──  runner sends the worker's next park
            (an in-place edit of V was made on V's own memory: nothing comes back)
            (a swap's replacement rode back inside the park; the proxy substitutes it into V)
        returns the possibly-edited V into the forward pass
```

- A **read** (`model.layer.output`) crosses only when the worker is resumed: the
  value rides in `Resume`, as ids and memory handles. Locations no worker is
  parked on never cross.
- A **swap** (`model.layer.output = x`) rides back in the worker's `Park` (its
  pending event carries the replacement); the proxy substitutes it.
- An **in-place edit** (`model.layer.output[:] = 0`) needs no message.
- `Park(id, None)` means the worker finished.
- After the run, `check_dangling` finds proxies still parked (workers that wanted
  something the run never delivered), classifies each as nnsight's
  `dangling_unwind` does, and sends `Throw` with the kind; the runner throws
  `OutOfOrderError` into that worker, or warns, for an open-ended `tracer.iter`
  that outran the model, or raises the base barrier `ValueError`, for a
  `tracer.barrier()` round that could never release.
- `tracer.stop()` in a worker raises `EarlyStopException`; the runner sends `Stop`,
  the proxy re-raises it into the forward pass, and the model's interleaver swallows
  it as an intentional early stop. The runner holds its own copy of the stop until
  the host's `Done`: the host still serves the other workers parked on that visit
  and sends `Done` after every run, and a `Done` left unread would be the first
  thing the session's next trace read (#362).

Why one proxy **per** worker (not a single forwarder)? Two reasons:
1. **Per-mediator iteration.** Each worker tracks occurrences independently; the
   host must too, so each park keeps its own resolved occurrence rather than
   being collapsed onto a shared one.
2. **Batch slicing.** Each worker owns a slice of a batched forward pass. The
   runner ships each worker's `batch_group` (its `[start, size]` rows) in the
   `Interleave` message; the host sets it on the proxy and registers the batcher on
   the interleaver, so nnsight's own `narrow`/`widen` pull *that worker's* rows out
   of an activation on a read and stitch an edit back on a swap. A read is then a
   view of the batch, and the runner's tensor is over those rows of the batch's
   memory.

### Iteration authority lives on the host

A location can be reached many times in one run (a generation loop revisits every
module per token). nnsight tags each visit with an occurrence index and lets
`tracer.iter` pin a worker to specific steps. That machinery is split between two
methods — `Mediator.handle` *counts* visits and *relaxes* the pin, while
`Mediator.event` *tags* a park from that count. To avoid a shadow counter, the
sandbox moves **all** of it to the host:

- Patched `Mediator.event` (runner) parks **unresolved**: it sends the raw
  location plus the worker's current pin, leaving `iteration` for the host.
- The proxy (host) owns the counter, resolves the occurrence in `adopt`, matches
  in `handle`, and on each `Resume` **pushes the pin back** so `tracer.iter`
  relaxation stays in lockstep with the worker — except when answering a
  control request, which carried no pin: the worker may have advanced its own
  since its last model park (a `tracer.iter` step lands between parks), so the
  host's copy is stale there and the answer is a `Reply`, which has no pin and
  leaves the worker's standing.

A park crosses the socket as nnsight's `Pending` named tuple, which carries the
occurrence as its own field alongside the undecorated location. The interleaver
reads both by name — it builds its parked-location set from `pending.provider`
and matches a visit on `.provider` and `.iteration` — so a bare tuple of the
same values in the same order does not substitute for one.

### Source instrumentation lives on the host too

`.source` decomposes a forward into operations, and the forward that runs is the
host's — so everything source builds has to land there, and only a *description*
ever crosses: the operation names/lines/text (the `Compiled`'s code object
cannot pickle), from which the runner builds an `IPCSource`. One level is a
`Source` request: the host instruments the module's forward
(`controls.source`) and replies with the description. **Recursive** `.source`
(drilling into a call the forward makes) can't be served at park time, because
the drilled-into callable is a live value that only exists mid-forward: base
nnsight resolves it by parking on `{path}.fn` until the op fires. The sandbox
keeps that shape — the runner's patched `SourceEnvoy.source` arms the host with
a `Source` request carrying the *op path* (mark `interleaver.sourced[path] = None`,
so `run_op` serves the callable at `{path}.fn`), then parks on `{path}.fn` as
the base does — but what that park is served is again a description, never the
callable (#312): at the serve moment (`MediatorProxy.switch` →
`controls.serve_recursive_source`) the host classifies the live value with
the base checks, instruments its own copy into `interleaver.sourced` — the copy
`run_op` then runs, making the inner ops ordinary locations the proxies serve —
and ships the one-level reply shape, from which the runner builds another
`IPCSource`: recursive source is IPCSource all the way down. On refusal (a
submodule target, an assignment, a callable with no Python source) the host
builds nothing and ships a `SourceNotAvailable` with the base wording, which
the runner raises from the worker's own frame, exactly as the trusted path does — so neither the callable nor a whole
weighted submodule ever crosses the socket just to be refused.

### Barrier authority lives on the host too

`tracer.barrier()` is the one primitive where base nnsight coordinates
worker-to-worker rather than worker-to-model: `Barrier.__call__` counts arrivals
in its own `_waiting` list and the last one releases the others by switching
them directly. In the sandbox all the workers live in the runner, so that
release *worked* — but entirely out of the host's sight: a released worker's
next park was stashed on its own mediator and never crossed, the host proxy
kept the stale barrier park, every post-barrier read went unserved, and the
worker's saves were silently dropped while the dangling check mistook the park
for a `tracer.iter` overrun and merely warned (#294).

So the counting moved to the host, beside the occurrence counter and the pin:

- The runner patches `Barrier.__call__` (`adapters.ipc_barrier`) so **every** arrival
  parks over the socket — `Pending(Event.BARRIER, "barrier:<id>", None, n)`,
  the barrier's identity and the count it was built with, no pin. Nothing is
  counted or released runner-side.
- The host (`SandboxDriver.barrier_arrival`, reached from `MediatorProxy.adopt`)
  accumulates arrivals per barrier id and, at `n`, clears the round *before*
  resuming anyone (so a reused barrier rounds correctly) and releases the
  waiters sequentially — earlier arrivals first, the completing one last,
  mirroring the base. Each release is an ordinary `Reply`→`Park` exchange
  with empty args (a barrier park carries no pin, exactly like a control
  request), so the released worker's next park always crosses and joins
  the run — whether the round completed among the initial parks in
  `_build_proxies` or mid-visit, where the base interleaver's `handle` loop
  already serves a worker released into the location it is still serving.

---

---

## Gradients

Sharing a tensor's memory shares none of its graph: each process records only
its own operations. The model's graph is on the host and the block's is in the
runner, and [`autograd.py`](autograd.py) joins them where tensors cross, using
the ids in the link's table.

**In the runner**, a tensor that crosses and requires grad gets a `Boundary`
attached in place, so it keeps its memory and can still be edited in place:

- a value read from the model, when the host's tensor requires grad;
- a value the block edited in place with something that requires grad, which
  the runner notices on its next message (`RunnerGraph.changed`) and tells the
  host about then.

A gradient that arrives at a boundary belongs to the host, so the runner's
backward stops there and reports it. A tensor the block made and sent to the
model is kept as it is, with the ids its graph reaches. A read the block called
`requires_grad_()` on is made a leaf on the host too.

**On the host**, a tensor that arrives with a graph behind it gets a
`FromRunner` attached in place. Its backward sends the gradient to the runner
(`GradRequest`), which takes it through its own graph, stopping at boundaries,
and answers with what arrived at each (`GradReply`).

**A backward pass** (`adapters.run_backward`) runs the runner's half first, to
the boundaries, and sends what arrived there in a `Backward` request. The host
then runs **one** backward from those tensors (`controls.backward`), calling
back into the runner at each `FromRunner`. One pass, and not turns between the
two processes, because a host tensor whose gradient arrives along two paths
would otherwise show half of it inside a `with loss.backward():` block. The
host answers with what its leaves collected, which the runner adds to its own.

**A backward block** (`with loss.backward():`) runs in the runner as one more
worker. Reading or assigning `tensor.grad` in it parks on `grad.{id}`, the
host hooks its tensor for that id (`HostGraph.watch`) and serves the gradient
when its backward gets there: one exchange per read.

**When a trace ends**, the runner drops the graphs behind the tensors it sent
in that trace and the host drops the tensors it attached (`end_trace` on each).
The two halves hold each other in a loop that neither process can free alone,
and this is where it is cut. So a later backward can reach a value **read** in
an earlier trace, and one that would have to go through an earlier trace's
**edit** is refused (`autograd.STALE`). A backward between two traces of a
session is the same request, sent as a message of its own.

A tensor the block gives a module between two traces crosses with its graph
too, and nothing releases that until the next trace ends. So a backward through
such a call works until then and is refused (`autograd.STALE`) after, and a loop
of calls on tensors that require grad, with no trace in it, holds one argument
per call in the runner for as long as it runs.

**Lifetime.** The boundary on a read holds the read's memory, so the host keeps
its tensor for as long as a gradient can still arrive there, which can be long
after the block dropped its own handle.

---

## Saved values

The non-sandbox path collects the block's `nnsight.save()`-marked locals and
`torch.save`s them for upload. In the sandbox, the block runs in the runner, so:

- The **runner** collects the marked locals (same `_saves()` / frame-locals filter
  as `BaseModelDeployment.execute`) and `torch.save`s them with the shared
  CPU-relocating `cpu_pickle_module` (imported from `deployments/modeling/util.py`),
  then ships the **bytes** in `End`.
- The **host** uploads those bytes directly via `upload_bytes` — no unpickle/repickle
  round-trip.

---

---

## Why the adapters are installed only in the runner

`adapters.install` rebinds `Mediator.event`, grafts `IPCEnvoy`'s overrides onto
the base `Envoy`, and replaces torch's backward entry points, **process-wide**.
On the host that would break the real model (its `interleave` would start
forwarding to a socket instead of running the forward pass). So `runner.build`
calls it, once, as a runner process starts, and nothing on the host does.
Importing `adapters` changes nothing, so a test or a host-side module can import
any sandbox module. This is also why the handoff is a plain `Payload` message
rather than a pickled callable: the runner already knows to run `execute.run`.

The runner runs as `python -m ndif.services.ray.sandbox.runner <socket> <parent pid> runner|template [model_key]`
(with the repo root on `PYTHONPATH`), i.e. as a normal `ndif` submodule, so it can reuse ndif
helpers rather than duplicate them: `execute.run` deserializes via nnsight's own
`RequestModel.deserialize(..., unpickler=...)` (an unpickler hook
added to nnsight), and imports `cpu_pickle_module` from `deployments/modeling/util`.
The `__init__` chain down to the runner is empty, so this stays light.

The whole-class Envoy patch (rather than a single-method monkeypatch) is needed
because the tracer's root envoy is a model-wrapper *subclass*
(`TransformersModel → … → Envoy`) that inherits `interleave`; rebinding the module's
`Envoy` name wouldn't reach it, so the overrides are grafted onto the base class
every envoy shares.

---

## Limits

- **Not a security boundary.** See the caveat at the top: no hardening beyond
  the network, and whole GPU allocations are shared.
- **GPU only.** A model on the CPU refuses untrusted requests
  (`UntrustedOnCPUError`). There is no GPU memory to share.
- **No tensor parallelism.** The model has to be in one process.
- **The model's weights are out of reach.** A weight in a value the block reads
  is a clone, an edit of it is lost, and its gradient is refused
  (`autograd.WEIGHT`). `model.lm_head.weight` itself resolves to the runner's
  meta parameter, which has a shape and no data.
- **A tensor that is not on a GPU crosses as a copy**, so an in-place edit of
  it does not reach the other process.
- **Gradients.** Refused in the runner, each with a message:
  `torch.autograd.grad`, `create_graph`, `inputs=`, a backward from several
  tensors, a backward inside a backward block, a backward block outside a
  trace, `register_hook` and `retain_grad()` on a value read from the model
  (their hook would be on the runner's tensor, where the model's gradient
  never arrives), a backward through an earlier trace's edit (`STALE`), and a
  gradient that would have to reach a read as it was before a later in-place
  edit of it (`EDITED`). Inside a backward block, `.grad` is served for tensors
  the model has, read from it or given to it.
- **A runner's GPU memory is capped but not booked.** It may allocate what the
  model's budget leaves on each card after the weights, on top of that budget,
  so a card booked full can still run out.
- **exec_ms spans the whole run.** `ExecutionTimeMetric` / `GPUMemMetric` /
  `RequestResponseSizeMetric`, the structured `event()` logs, and the
  `deserialize_ms` / `upload_ms` split are all emitted. `exec_ms` covers the
  whole worker-thread body (deserialize + execute) for **both** base and
  sandbox, so it overlaps `deserialize_ms`.

---

## Wire protocol

The message catalog is [`messages.py`](messages.py): one class per message, with
what it carries in its docstring. In brief:

- **host → runner:** `Payload`, `Resume`, `Reply`, `Throw`, `CacheHit`, `Done`, `GradRequest`
- **runner → host:** `Interleave`, `Park`, `Stop`, `Print`, `End`, `Failed`, `GradReply`
- **control requests, carried by a `Park`:** `Source`, `Call`, `Devices`, `Observe`, `Backward`

Between two traces of a session there is no worker to park. `Call`, `Devices`
and `Backward` are then messages of their own, which `SandboxDriver.pump`
answers with a `Reply`.

Every message travels in an envelope with two more things: the ids of the
other end's tensors that the sender has dropped, and the tensors whose graph
the other end has to be told about (`Link.send`).
