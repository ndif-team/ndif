---
title: Error Messages
one_liner: Exact-text lookup for every error NDIF produces — what the user sees, what the server logs say, whose fault it is, and whether retrying helps.
tags: [errors, reference, api, queue, sandbox]
related: [docs/operating/troubleshooting.md, docs/runbooks/trace-a-users-failed-job.md, docs/runbooks/debug-a-stuck-request.md, docs/concepts/status-and-results.md, docs/concepts/request-lifecycle.md, docs/reference/http-api.md, docs/developing/model-actor.md, docs/developing/sandbox-internals.md, docs/developing/queue-internals.md, docs/developing/nnsight-integration.md]
sources: [src/ndif/common/errors.py, src/ndif/services/api/app.py, src/ndif/services/api/auth.py, src/ndif/services/api/versioning.py, src/ndif/services/ray/queue/dispatcher.py, src/ndif/services/ray/queue/processor.py, src/ndif/services/ray/queue/replica.py, src/ndif/services/ray/deployments/modeling/base.py, src/ndif/services/ray/deployments/modeling/util.py, src/ndif/services/ray/sandbox/driver.py, src/ndif/services/ray/sandbox/host.py, src/ndif/services/ray/sandbox/wire.py, src/ndif/services/ray/sandbox/model.py, src/ndif/common/providers/ray.py, src/ndif/common/providers/objectstore.py, src/ndif/cli/lib/_common.py]
---

# Error Messages

Find the text a user pasted, or a line from the server logs, and read across.
For a whole-stack symptom (a service won't start, everything hangs) start at
[Troubleshooting](../operating/troubleshooting.md) instead.

## Read the shape first

- **A Python traceback ending in the user's own lines** — their code ran and
  raised. A user error, never fatal to the replica. Stop looking at the server.
  Only nnsight's frames are stripped, so asyncio, Ray, NDIF and torch/transformers
  frames come first; judge by the last frames. A traceback whose last frames are
  greenlet/threading or NDIF paths is a server fault, not the user's.
- **One prose sentence, no frames** — the server refused or failed the request,
  and the sentence says which. A rejected payload is deliberately a sentence: every
  frame at that point is server-side, so a traceback would leak module layout and
  tell the caller nothing (`src/ndif/common/errors.py` `RequestError`).
- **`RemoteError: Failed to send request: ...`** — rejected at ingress with an
  HTTP status; the request never entered the queue. nnsight's `RemoteBackend`
  unpacks FastAPI's `{"detail": ...}` body, so the user sees the server's own
  sentence. Every status after `RECEIVED` arrives on the `/subscribe` websocket
  (blocking) or `GET /response/{id}` (non-blocking), never as an HTTP code.

When the text points at a serialization or architecture problem, compare versions
before anything else: `ndif env` (the cluster) against `ndif env --local` (the
client), or `from nnsight import ndif; print(ndif.compare())` on the client.

Grep the logs by request id:
`{environment=~".+"} | json | request_id=\`<id>\`` in Grafana, or `just logs api`.
Model-actor records carry `service="model"`, not `service="ray"`, and the
dispatcher's `service="dispatcher"`.

## Rejected at ingress

Logged by `src/ndif/services/api/app.py` `log_http_exception` as
`api request rejected: <code>` (logger `ndif.api`; 5xx at ERROR, 4xx at INFO), with
the detail as a field.

A `POST /request` that fails after its key was checked also has its request
moved to `ERROR` (`error_request`), so it gets the usual `ndif.request` record
with the caller's `email`. What the client is sent is the same.

| Text the user sees (after `Failed to send request:`) | Code | Whose fault, and what to do | Retry? |
|---|---|---|---|
| `Missing or invalid API key. Please visit …` | 401 | User: auth is on and no `ndif-api-key` header arrived. Set `CONFIG.API.APIKEY` / `NDIF_API_KEY` on the client | after fixing |
| `Invalid API key format: '<key>'. API keys must be in the format: xxxxxxxx-…` | 400 | User: not a UUID — a truncated paste or a placeholder | after fixing |
| `Invalid API key.` | 403 | User: a well-formed key with no row in `keys`. Validity is exactly "the row exists" (`src/ndif/services/api/auth.py` `verify_api_key`) | after fixing |
| a pydantic error list, or `Invalid JSON: …` | 422 | Client/server schema mismatch on the `data` form field — upgrade nnsight (`src/ndif/services/api/auth.py` `validate_request`) | after fixing |
| `Service temporarily unavailable: compute backend is reconnecting. Please try again in a few minutes.` | 503 | Server: the `ray:connected` key is absent, so no dispatcher is alive: the Ray head is down or still starting, or the dispatcher has stopped. Also when the API cannot read Redis at all, which it logs as `could not read ray:connected` (`src/ndif/services/api/app.py` `require_ray_connection`) | yes |
| `Auth backend unavailable.` | 503 | Server: Postgres errored. Auth fails closed. Also logged as `API-key verification failed: Postgres unavailable` | yes |
| `Internal server error.` | 500 | Server: anything unhandled at ingress. The traceback is only in the API log, as `api unhandled error` (`log_unhandled_exception`) | maybe |
| `Could not retrieve cluster status.` / `Could not retrieve cluster env.` | 503 | Server: on `GET /status` or `/env`, the dispatcher's refresh from the controller failed (`_coalesced_fetch`) | yes |
| `Timed out waiting for cluster status.` / `… cluster env.` | 504 | Server: no refresh arrived within `NDIF_STATUS_TIMEOUT_S` / `NDIF_ENV_TIMEOUT_S` — the dispatcher is busy, wedged or gone | yes |

A 401 or 403 proves auth is configured: with `NDIF_POSTGRES_URL` unset,
`verify_api_key` returns before any key check.

### The client version gate

400s from `src/ndif/services/api/versioning.py` `validate_client_versions`, only
when `NDIF_MIN_NNSIGHT_VERSION` / `NDIF_MIN_PYTHON_VERSION` is set (see
[Configuration](../operating/configuration.md#the-client-version-gate)). User's
side in every case; retry after upgrading.

| Text the user sees | Meaning |
|---|---|
| ``Client nnsight version was not provided. This usually means an outdated nnsight; please `pip install --upgrade nnsight` and retry.`` | No `nnsight-version` header. Old clients don't send one; an nnsight run from a source tree with no installed distribution sends an empty one |
| `Malformed nnsight version '<v>'.` | Not parseable by `packaging.version.Version` |
| ``Client nnsight version X is below the minimum supported Y. Please `pip install --upgrade nnsight`.`` | Below the floor |
| `Client python version was not provided. …` | No `python-version` header |
| `Malformed python version '<v>'.` | Unparseable after major.minor is taken |
| `Client python version 3.9 is below the minimum supported 3.10. Please update python.` | Below the floor; only major.minor is compared |

## ERROR responses

The request was accepted and something failed later. `RemoteBackend` raises
`RemoteError(response.description)`, so the description is the text.

| Text the user sees | What the server logs say | Whose fault | Fatal? Retry? |
|---|---|---|---|
| A traceback through the user's own lines | `model execution errored` (`ndif.modeling`); `error_type` is the exception's class — on the sandboxed path the terminal exception carried by `RunnerError`, not the wrapper | User | Not fatal. Retry is pointless until the code changes. A CUDA error that breaks the CUDA context is the exception — [below](#the-fatal-cuda-errors) |
| `OutOfOrderError: '<location>' was requested but the model already ran past it` | as above | User: a block accessed modules out of forward-pass order | Not fatal |
| `ValueError: A barrier was never reached by every block it waits for; check the count it was created with` | as above | User: a `tracer.barrier(n)` whose `n` exceeds the blocks that call it | Not fatal |
| `Your request payload could not be read (<Type>: <detail>). It may be truncated or corrupted in transit, …` | the same sentence | User or network: truncated, corrupted, or compressed differently than `compress` declared. A `ModuleNotFoundError` in `<detail>` means the block references a package the server lacks; an `AttributeError`/`UnpicklingError` on a class means mismatched nnsight versions | Not fatal. Re-send once; if it repeats, compare versions |
| `The model architecture on this server doesn't match the one your code was traced against: it has no module at '<path>'.` followed by the `ndif.compare()` recipe | the same sentence | User's environment: the client built a different module tree, nearly always a `transformers` difference. `<path>` is the *first* diverging path, not the layer the user reached for | Not fatal. Align versions, then retry |
| `This model is deployed on the CPU, and requests without trusted access need a model on a GPU. Ask the maintainers of this NDIF server for a GPU deployment of the model, or for trusted access.` | the same sentence, `error_type=UntrustedOnCPUError` | Operator, untrusted requests only: the model is not on a GPU, and the sandbox shares the model's activations with the runner as GPU memory (`src/ndif/services/ray/sandbox/model.py` `SandboxModelDeployment.run_in_runner`) | Not fatal. The same request fails the same way until the model is deployed on a GPU or the key has the `trusted` tag |
| `This model is served by vLLM, which runs a request's code inside the engine. That needs trusted access; ask the maintainers of this NDIF server for it.` | the same sentence, `error_type=UntrustedOnVLLMError` | Untrusted requests only: a vLLM replica has no runner for a block's interventions (`src/ndif/services/ray/vllm/model.py` `VLLMModelDeployment.execute`) | Not fatal. The same request fails the same way until the key has the `trusted` tag |
| `Runtime limit reached: your account gets X min of model runtime every Y min. Try again in N min.` | the same sentence, at WARNING with the user's `email` (`ndif.request`), from the API or a replica. `POST /request` also logs `api request rejected: 429` (`ndif.api`) | User: their requests ran longer than the [runtime limit](../concepts/auth-and-limits.md#runtime-limit) allows. Operator: the limit is the Redis key `runtime_limit`, and the `unlimited` tag exempts a key | Not fatal. Retry after `N` minutes |
| `Your job exceeded the execution timeout of {n}s.` | `model execution timed out`, `error_type=timeout` | Usually user. Only emitted when `NDIF_DEFAULT_EXECUTION_TIMEOUT_SECONDS` or a per-model `execution_timeout_seconds` is set — there is no default | Not fatal. The interrupt lands at a bytecode boundary and cannot preempt a running CUDA kernel; the sandboxed path also stops the runner process first |
| `Your job was cancelled or preempted by the server.` | `model execution cancelled`, `error_type=cancelled` | Operator: `ndif kill` of an executing request; the actor sends it after `Request cancelled by operator.` A HOT→WARM demotion (`BaseModelDeployment.to_cache`) re-queues instead (`src/ndif/services/ray/deployments/modeling/base.py` `BaseModelDeployment.run`) | Re-submit |
| `Request cancelled by operator.` (a blocking client shows this first `ERROR` with an empty description) | `ndif kill` prints `✓ Request <id> cancelled while executing.` for an executing request | Operator: `ndif kill`. A queued request is removed and errored. An executing one is errored, then cancelled on the actor, which follows with the sentence above once it has stopped the block — see [Killed jobs](../runbooks/trace-a-users-failed-job.md#killed-jobs) (`src/ndif/services/ray/queue/dispatcher.py` `Dispatcher.kill`) | Re-submit |
| `Replica was evicted while processing your request. Sorry for the inconvenience. Please try again later.` | `request errored: cancelled mid-dispatch`, `error_type=cancelled` (`ndif.queue.replica`) | Server: the replica's worker task was cancelled mid-dispatch by a purge (`src/ndif/services/ray/queue/replica.py` `Replica.dispatch`). It arrives *second*, after the specific message: a blocking client has already raised on the first; a non-blocking job's stored response shows this sentence until the still-running actor's own final response (`COMPLETED`, or an `ERROR`) overwrites it | Retry |
| `Error submitting request to model deployment. Please try again later. Sorry for the inconvenience.` | `request errored during execution` (`ndif.queue.replica`) with the traceback; `error_type` is the Ray-side exception class | Server: the dispatch to the actor failed with something that is not an eviction. If the class is `ActorUnavailableError` the actor is restarting after a fatal CUDA error and the worker waits for it | Retry |
| `Error provisioning model. Please try again later. Sorry for the inconvenience.` / `Error starting model. Please try again later.` | the same text (`ndif.queue.processor`) with the traceback | Server: the controller could not place or ready a replica and did not say why. The failing phase picks the wording. Every queued request for that model gets it at once (`src/ndif/services/ray/queue/processor.py` `Processor.start`, `Processor.purge`) | Retry later |
| `Could not deploy this model. <reason>` | the same, with the controller's text | Usually the caller: a mistyped `repo_id`, a gated repo, or `CANT_ACCOMMODATE` on a full cluster. Only a controller `DeploymentError` is forwarded this way, truncated to `_MAX_REASON_CHARS`; the reason can embed a server-side Hugging Face traceback | Not until the reason is fixed — see [Model OOM on deploy](../runbooks/model-oom-on-deploy.md) for capacity |
| ``Could not deploy this model. This model runs code from its own repository (trust_remote_code=True), and deploying such a model needs an API key with the `trust_remote_code` or `trusted` tag. Ask an NDIF admin to deploy it, or to grant your key the tag.`` | the same (`ndif.queue.processor`), stage `PROVISIONING` | The model key carries `trust_remote_code`, nothing is running, and no queued request's API key has the tag (`Processor.start`; [Auth and Limits](../concepts/auth-and-limits.md#trust_remote_code)). Every queued request for that key gets it | Not by retrying: an admin deploys it (`ndif deploy --trust-remote-code`, or the dashboard) or grants the key the `trust_remote_code` tag — [Enable auth](../runbooks/enable-auth.md) |
| `Could not deploy this model. It is served by vLLM, and a vLLM deployment is made by an operator of this NDIF server.` | the same (`ndif.queue.processor`), stage `PROVISIONING` | The model key names nnsight's `VLLM` class and no replica serves it (`Cluster.deploy`). The default actor cannot load such a key | Not by retrying: an operator deploys it — [vLLM deployments](../operating/vllm.md) |
| A traceback ending in greenlet/threading frames: `ValueError: Cannot switch to a different thread` or `… parent cannot be on a different thread` | `model execution errored` | Server: new work was dispatched to a replica whose killed block is still running | Restart the replica ([Debug a stuck request](../runbooks/debug-a-stuck-request.md#step-8--unstick-it)), then retry |

### The fatal CUDA errors

A CUDA error such as `device-side assert triggered`, `an illegal memory access was
encountered` or `unspecified launch failure` breaks the process's CUDA context:
every later CUDA call in the process fails, including the `synchronize` in
`BaseModelDeployment.cleanup` after the request. When that raises, `run()` restarts
the actor (`src/ndif/services/ray/deployments/modeling/base.py`
`BaseModelDeployment.restart`) and Ray brings it back with a reload. The
triggering user still gets their traceback; every other user of that model waits
out a load cycle.

`uncorrectable ECC error encountered` and `unrecognized error code` are a hardware
fault, not a user's mistake: the GPU reported a
memory error it could not correct (`Xid 48` in the node's kernel log), and the
driver ended the CUDA context of the processes on that card. The replica comes
back on the same card. If it faults again, the card needs a reset by whoever
runs the node.

## No error text at all

| What happens | What the server logs say | Meaning |
|---|---|---|
| The status shows `QUEUED` a second time | `Replica … evicted (<class>) — re-queueing request, dropping from pool.`, `error_type=evicted:<class>` | An eviction — `CachedActorError` (demoted to WARM, before or during the run, including a run that failed because its weights were moved to CPU under it), `ActorDiedError`, or a `ValueError` from the actor lookup (`src/ndif/services/ray/queue/replica.py` `EVICTED_ERRORS`). The request goes back to the front of its queue and re-runs from the start; a demotion mid-run also logs `model execution preempted; requeued` |
| Sits on `RECEIVED`, `QUEUED`, `PROVISIONING` or `DEPLOYING` | — | [Debug a stuck request](../runbooks/debug-a-stuck-request.md) |
| `COMPLETED` with no saves, no error | — | Early stop (`tracer.stop()`) is normal; otherwise a client-side `.save()` question for nnsight |
| A warning that a `tracer.iter` loop outran the model | — | Not an error: the iterations that were reached are kept |

An exception raised inside an actor reaches the dispatcher as a `RayTaskError`
that is also an instance of the original class, so the eviction check
(`src/ndif/services/ray/queue/replica.py` `Replica.dispatch`) is a plain
`isinstance`. Over Ray Client, in the CLI and the dashboard, the wrapper arrives
plain and the cause is on `.cause`.

## After `COMPLETED`: download failures

The job succeeded. `data` is either the result itself or, above the inline cap and
for every non-blocking job, a presigned URL the client fetches from the object
store ([Status and Results](../concepts/status-and-results.md)).

| Text the user sees | Whose fault | Fix |
|---|---|---|
| `httpx.ConnectError: [Errno -2] Name or service not known` (or a hang) | Operator | The URL was signed for a host the client cannot reach. `NDIF_OBJECT_STORE_PUBLIC_URL` must be the address *the client* resolves; empty, it falls back to `NDIF_OBJECT_STORE_URL` (`src/ndif/common/providers/objectstore.py` `ObjectStoreProvider`). See [Production](../operating/production.md#3-real-object-storage-reachable-from-two-networks) |
| `403 SignatureDoesNotMatch` | Operator | Signed with different credentials than the store accepts, or a proxy rewrote the Host header |
| An `httpx.HTTPStatusError` for a `404`, body `NoSuchBucket` | Operator | A different S3 server answered at the public URL: `NDIF_OBJECT_STORE_PUBLIC_URL` is wrong, or the client's tunnel to it lands on another store |
| `403 Request has expired` | User | Presigned URLs live one hour (`ObjectStoreProvider.presigned_get`); a non-blocking job polled later gets a stale URL. Re-run |
| Download works, `torch.load` fails | Client | A compression mismatch: the client decompresses only if it set `compress` |

## The websocket closes mid-run

| Signature | What happened to the job |
|---|---|
| Closed abnormally, no `ERROR` first | The API restarted, and the websocket went with it. The job was not dropped — the queue lives in the dispatcher, on the Ray head — but nothing replays its statuses or its result to a new connection. Re-submit |
| Closed after a long silent stretch | An idle proxy or load balancer timed out. The job is still running; nothing replays it |
| `KeyboardInterrupt` | The client stopped listening; the server keeps going |

A blocking job stores nothing to poll afterwards. Submit with
`remote=True, blocking=False` to survive a disconnect: each non-`LOG` status is
written to `responses/{id}.json` and `GET /response/{id}` reads the latest. A 404
there means "nothing recorded yet", and the client treats it as still running.

## Exceptions only the logs show

| Exception | Raised by | Meaning |
|---|---|---|
| `RunnerError` | `src/ndif/services/ray/sandbox/driver.py` `SandboxDriver.pump` | The user's block raised in the runner. Carries the runner-formatted traceback text and `cause_type`; `SandboxModelDeployment.format_error` returns it verbatim, non-fatal. Always user code |
| `ProtocolError` | `src/ndif/services/ray/sandbox/wire.py` `Link.receive` | The host and the runner fell out of step: a message arrived that the receiver was not waiting for. The text names both. A fault in the sandbox, not in user code |
| `CachedActorError` | `src/ndif/services/ray/deployments/modeling/base.py` `BaseModelDeployment.run` | The actor is WARM, or was demoted mid-run. Raised outside the user-error path on purpose so the queue re-queues |
| `asyncio.CancelledError` | `src/ndif/services/ray/queue/replica.py` `Replica.dispatch` | A worker task cancelled by a purge; answered with the eviction sentence above, then re-raised |
| `ConnectionError: connection closed before message complete` | `src/ndif/services/ray/sandbox/wire.py` `recvn` | The runner died, or was stopped. Expected during a timeout or cancel (`SandboxModelDeployment.interrupt` stops it to unblock the host); a real crash otherwise |
| `RuntimeError: runner process exited before its socket was ready` | `src/ndif/services/ray/sandbox/host.py` `wait_for` | The runner, or the pool's template, crashed before it bound its socket: at import, or a forked runner starting CUDA. Its stderr is already in the actor's log |
| `TimeoutError: timed out waiting for the runner socket` | `wait_for` | The socket did not accept in time: 30 s for a runner `spawn` starts, 60 s for one `Template.fork` forks, 300 s for the template. A very slow import, a Hub that rate-limits the meta model's build, or a full `/tmp` |
| `torch.cuda.OutOfMemoryError` at load | `BaseModelDeployment.load_from_disk` | Sizing: the estimate was too small, or the GPU was not actually free. Reaches users as `Error starting model.` — [Model OOM on deploy](../runbooks/model-oom-on-deploy.md) |
| `RuntimeError: '<name>' is still on the meta device …` / `… is on 'cpu', expected one of CUDA devices […]` / `… is on cuda:N, outside the assigned set […]` / `No tensors were placed on assigned GPUs […]` | `src/ndif/services/ray/deployments/modeling/util.py` `verify_device_placement` | The load did not land on the granted GPUs; `cpu` means the budget was too small and accelerate offloaded the overflow |
| An HF error about `trust_remote_code` | the evaluator or the load | The repo ships custom modelling code and the model key lacks `trust_remote_code`; the client loads with `trust_remote_code=True`, or an admin deploys with `--trust-remote-code` ([the key field](../operating/models-and-deployment.md#trust_remote_code-in-the-model-key)) |
| `Failed to look up actor with name 'Dispatcher'` | Ray, through `src/ndif/cli/lib/dispatcher.py` | CLI (`ndif queue`, `ndif kill`). The head answers and the dispatcher is not running: transient while the head starts, persistent if `start.sh` never launched it |
| `NDIFConnectivityError: Cannot connect to Ray at <url>: …` | `src/ndif/cli/lib/_common.py` `ensure_ray_connected` | CLI and dashboard only. Ray is down, the address isn't listening, or the `Controller` actor is missing from the `NDIF` namespace (`RayProvider.connected`) |

An OOM *during* a request is a different case: the weights fit and the
activations didn't. The user gets a CUDA traceback, the replica stays healthy, and
the fix is their batch, sequence length or saved activations — or more padding.

An isolated `request errored during execution` needs no action: the replica
already told the user.

## CLI output

`ndif evict` and `ndif restart` print `✗ <model_key>: nothing to evict` and
`✗ <model_key>: no HOT replicas to restart` as failures but exit 0. Check the
output, not the exit code, in a script.
