---
title: Redis Keys Reference
one_liner: Every Redis key, channel and stream NDIF uses — type, writer, reader, TTL and the env var that controls it.
tags: [reference, redis, api, queue, cli]
related: [docs/developing/redis-layer.md, docs/developing/providers.md, docs/developing/queue-internals.md, docs/reference/env-vars.md, docs/concepts/status-and-results.md, docs/runbooks/debug-a-stuck-request.md]
sources: [src/ndif/common/redis/status.py, src/ndif/common/redis/env.py, src/ndif/common/redis/__init__.py, src/ndif/services/ray/queue/config.py, src/ndif/services/api/app.py, src/ndif/services/ray/queue/dispatcher.py, src/ndif/common/runtime_limit.py, src/ndif/common/schema/request.py, src/ndif/services/ray/sandbox/driver.py]
---

# Redis Keys Reference

## What this covers

Every key, pub/sub channel and stream any part of `src/ndif` touches, grouped by
subsystem. Names are literal unless shown with `{braces}`, which mark interpolated
parts. All names are top-level in the database `NDIF_REDIS_URL` names — there is no prefix.

The constants live in `src/ndif/common/redis/`, but not all of them: the queue key
comes from `src/ndif/services/ray/queue/config.py`, the `ray:connected` flag is an
inline literal in the dispatcher, and the response channels are named by a
request's `session_id`. For *why* each mechanism is shaped the way it is, see
[The Redis layer](../developing/redis-layer.md).

## Request queue

| Key | Type | Written by | Read by | TTL | Holds |
|---|---|---|---|---|---|
| `queue` | List | `POST /request` — `lpush` on the bytes client (`src/ndif/services/api/app.py` `create_request`) | `src/ndif/services/ray/queue/dispatcher.py` `Dispatcher.get` — `brpop`, one request per call | none | One pickled `BackendRequestModel` per element, payload blob included |

The name is `NDIF_QUEUE_KEY`, default `queue` (`QueueConfig.queue_key`). `lpush` +
`brpop` gives FIFO. The pickles are not UTF-8, which is one reason
`RedisProvider` keeps a separate non-decoding `async_bytes_client`. The blocking
pop waits `NDIF_QUEUE_FETCH_TIMEOUT_S`.

## Control-plane health

| Key | Type | Written by | Read by | TTL | Holds |
|---|---|---|---|---|---|
| `ray:connected` | String | `Dispatcher.heartbeat_worker` — `set ... ex=CONNECTED_TTL_S` every 10 s, the first once Redis answers; never deleted | `src/ndif/services/api/app.py` `require_ray_connection` | `CONNECTED_TTL_S`, **30s** | `"1"`. A heartbeat — presence is the signal |

Guards `POST /request`, `GET /status`, `GET /env` and `/connected`; absence yields
a 503 "compute backend is reconnecting".

## Cluster status and env caches

`/status` and `/env` share one mechanism (`src/ndif/services/api/app.py`
`_coalesced_fetch` on the API side; `Dispatcher.status_worker` and
`Dispatcher.env_worker` on the other). Constants in `src/ndif/common/redis/status.py`
and `src/ndif/common/redis/env.py`; rows below are for `status`, and the `env`
rows are identical with `env` in the name and `NDIF_ENV_TTL_S` (default **300s**)
/ `NDIF_ENV_TIMEOUT_S` (default 60s) as the TTLs.

| Key | Type | Written by | Read by | TTL | Holds |
|---|---|---|---|---|---|
| `status` | String | The worker — `set ... ex=STATUS_TTL_S`; deleted by `Dispatcher.startup` when a dispatcher starts | `_coalesced_fetch` | `NDIF_STATUS_TTL_S`, default **60s** | The controller's `status()` dict, JSON |
| `result:{request_id}` | String | `src/ndif/common/schema/request.py` `BackendRequestModel.respond` / `arespond` with `pickled=True`, in one pipeline with the publish of its notice | The API's `/subscribe` (`src/ndif/services/api/app.py` `subscribe`): `getdel` on the notice | `RESULT_TTL_S`, **600s**; normally consumed within milliseconds, and deleted at once when the notice reached no subscriber | The COMPLETED response's `.pickle()` bytes (`torch.save`), result blob included |
| `status:requested` | String | `_coalesced_fetch` — `SET NX EX timeout_s`; deleted by the worker on success and failure, and by `Dispatcher.startup` | Nobody reads the value — only the `NX` result matters | `NDIF_STATUS_TIMEOUT_S`, default **60s** | `"1"`. Coalescing lock; the TTL is a dead-man's switch |
| `status:trigger` | Stream | `_coalesced_fetch` — `xadd(..., maxlen=16, approximate=True)`, lock winner only | The worker — `xread(block=STREAM_BLOCK_MS, count=1)`, from the stream's newest entry when the worker started (`stream_tail`) | ~16 entries, no time TTL | `{"t": "1"}` — a doorbell; content unused |
| `status:ready` | Pub/sub channel | The worker — `"ok"` or `"error"` | Waiting `/status` requests | n/a | `"ok"` / `"error"` |

## Response channels

| Channel | Type | Published by | Subscribed by | TTL | Carries |
|---|---|---|---|---|---|
| `{session_id}` | Pub/sub channel | `src/ndif/common/schema/request.py` `BackendRequestModel.respond` / `arespond` — called by the queue's processor and replica workers, `Dispatcher.kill`, the model actor (`BaseModelDeployment.run`), `LogStream.write` (`src/ndif/services/ray/deployments/modeling/util.py`), and in the sandboxed path the `on_log` callback `SandboxModelDeployment.run_in_runner` hands `SandboxDriver` | The API's `/subscribe` websocket (`src/ndif/services/api/app.py` `subscribe`), on the bytes client, forwarding each message | n/a | A JSON `BackendResponseModel` (text frame), or for a COMPLETED response carrying the result itself (blob at most `ObjectStoreProvider.max_socket_result_bytes`) the notice `\x00result:{request_id}`; `/subscribe` `GETDEL`s that key and sends the response's `torch.save` bytes as a binary frame |

The inline result does not cross pub/sub: it is stored under `result:{request_id}`
and the channel carries only its notice.

`session_id` is a bare `uuid4().hex` minted per websocket and used as the channel
name with no prefix. The handler subscribes *before* sending the id to the client,
so the channel is live before any status can be published — pub/sub has no replay.

**What is published:** `QUEUED`, `RUNNING`, `COMPLETED`/`ERROR` and the other
transitions — but not `RECEIVED`, which is only the HTTP response to
`POST /request` (`create_request` builds it with `response`, not `respond`) —
plus `Status.LOG` messages carrying what the user's code prints. A chatty block
therefore produces hundreds of publishes on one channel.

A request with **no** `session_id` (non-blocking submit) has no channel: its latest
non-LOG response goes to the object store as JSON instead (see below), so its prints
are not retrievable.

## Runtime limit

| Key | Type | Written by | Read by | TTL | Holds |
|---|---|---|---|---|---|
| `runtime_limit` | String | the API as it starts, from `NDIF_RUNTIME_LIMIT` (`src/ndif/common/runtime_limit.py` `set_default`); an operator — `redis-cli set runtime_limit 30/60` | `limit`, on every check, in the API and the dispatcher | none | The limit as `X/Y`. No key, or a value that is not `X/Y`, is no limit |
| `runtime` | Sorted set | `charge` — `zadd GT` + `zincrby` in one transaction, after each run by a user who has a limit | `budget` — `zscore`, for `POST /request`, `GET /whoami` and each replica before a run | none | One member per user `email`; the score is the Unix time at which that user's runtime budget is back at zero |

A user is refused while their score is in the future
([Auth and limits](../concepts/auth-and-limits.md#runtime-limit)), so
`zrangebyscore runtime <now> +inf` lists who is out of runtime. A user with no
member has a full budget. Losing Redis gives every user one, and leaves no
limit until the API starts again or the key is set by hand.

## Not in Redis

Two object-store keys that look like they belong here:

| Key | Store | Written by | Read by |
|---|---|---|---|
| `responses/{request_id}.json` | Object store bucket (`NDIF_OBJECT_STORE_BUCKET`) | `respond`/`arespond` for non-blocking requests (key from `_response_key` in `src/ndif/common/schema/request.py`) | `GET /response/{id}` (`get_response`) |
| `{request_id}.pt` | Same bucket | `BaseModelDeployment.upload_bytes`, when the result exceeds the inline cap or the request is non-blocking | The client, via the presigned URL in the COMPLETED response's `data` |

## Inspecting a live instance

```bash
# Everything currently set (small enough to eyeball — NDIF uses ~10 keys)
redis-cli -u "$NDIF_REDIS_URL" keys '*'

# Queue depth, and whether a dispatcher is running its loop
redis-cli -u "$NDIF_REDIS_URL" llen queue
redis-cli -u "$NDIF_REDIS_URL" get ray:connected

# The cached status and its remaining TTL
redis-cli -u "$NDIF_REDIS_URL" get status
redis-cli -u "$NDIF_REDIS_URL" ttl status

# Is a refresh in flight / stuck?
redis-cli -u "$NDIF_REDIS_URL" get status:requested
redis-cli -u "$NDIF_REDIS_URL" xlen status:trigger

# Watch every status update for one session (get the id from the client)
redis-cli -u "$NDIF_REDIS_URL" subscribe <session_id>
```

`ndif queue` reports what the dispatcher holds after it has popped a request,
which is not in Redis: it asks the Dispatcher actor over Ray. `ndif info` /
`ndif doctor` check that Redis answers `PING` at all
(`src/ndif/cli/lib/checks.py` `check_redis`).

> **Gotcha:** deleting `status:requested` by hand while a refresh is genuinely in
> flight lets a second refresh start; deleting `ray:connected` makes every guarded
> endpoint 503 until the dispatcher's next renewal, within 10 s. Neither is
> corrupting, but both will confuse a debugging session.

> **Gotcha:** these names are unprefixed, so two NDIF deployments pointed at one
> Redis will share `queue`, `status` and `ray:connected` and interfere. Give each
> its own instance, or its own database number in `NDIF_REDIS_URL`.

## Related

- [redis-layer.md](../developing/redis-layer.md) — the handshakes these keys implement.
- [providers.md](../developing/providers.md) — the three Redis clients and their modes.
- [queue-internals.md](../developing/queue-internals.md) — what happens after a request is popped.
- [env-vars.md](env-vars.md) — the TTL and timeout vars in the wider table.
