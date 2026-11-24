"""The runtime limit: a user gets X minutes of model runtime every Y minutes.

The limit is the text ``X/Y`` in the Redis key ``runtime_limit``, read on every
check. The API writes ``NDIF_RUNTIME_LIMIT`` to it as it starts
(:func:`set_default`), and ``redis-cli set`` changes it on a running deployment.
No key, or a value that is not ``X/Y``, is no limit, and a request tagged
``unlimited`` is exempt.

The API refuses a request whose user is out of runtime (:func:`refusal`). A
replica asks again before it runs one, for the requests that were already
queued, and calls :func:`charge` with the time the run took. A running request
is never stopped, so a user can overdraw, and pays the overdraft back before
their next request is accepted.

The budget refills continuously, X minutes per Y. A user's whole state is one
number in the Redis sorted set ``runtime``: the time their budget is back at
zero. It is in the future for a user who has overdrawn. Running for ``s``
seconds moves it ``s * Y / X`` seconds later. A budget that was at zero Y
minutes ago is full, and gets no fuller.
"""

import logging
import math
import os
import time
from typing import Collection, Optional, Tuple

from .providers.redis import RedisProvider

logger = logging.getLogger("ndif.runtime_limit")

LIMIT_KEY = "runtime_limit"
BUDGET_KEY = "runtime"


def set_default() -> None:
    """Write ``NDIF_RUNTIME_LIMIT`` to Redis, when it is set."""
    default = os.environ.get("NDIF_RUNTIME_LIMIT")
    if not default:
        return
    try:
        RedisProvider.sync_client.set(LIMIT_KEY, default)
    except Exception as error:
        # The API still starts. There is no limit until the key is written.
        logger.warning(f"runtime limit not set: {type(error).__name__}: {error}")


async def limit(email: Optional[str], tags: Collection[str]) -> Optional[Tuple[int, int]]:
    """``(X, Y)`` for a user, or ``None`` for no limit."""
    if not email or "unlimited" in tags:
        return None
    text = await RedisProvider.async_client.get(LIMIT_KEY) or ""
    try:
        minutes, per_minutes = map(int, text.split("/"))
    except ValueError:
        return None
    return (minutes, per_minutes) if minutes > 0 and per_minutes > 0 else None


async def budget(email: Optional[str], tags: Collection[str]) -> Optional[dict]:
    """A user's limit and what is left of it, or ``None`` for no limit.

    ``remaining_minutes`` is negative for a user who has overdrawn.
    """
    runtime = await limit(email, tags)
    if runtime is None:
        return None
    minutes, per_minutes = runtime
    zero_at = await RedisProvider.async_client.zscore(BUDGET_KEY, email) or 0
    remaining = min(minutes, (time.time() - zero_at) / 60 * minutes / per_minutes)
    return {"minutes": minutes, "per_minutes": per_minutes, "remaining_minutes": remaining}


async def refusal(email: Optional[str], tags: Collection[str]) -> Optional[str]:
    """The error for a user who is out of runtime, else ``None``."""
    left = await budget(email, tags)
    if left is None or left["remaining_minutes"] >= 0:
        return None
    wait = -left["remaining_minutes"] * left["per_minutes"] / left["minutes"]
    return (
        f"Runtime limit reached: your account gets {left['minutes']} min of model "
        f"runtime every {left['per_minutes']} min. Try again in {math.ceil(wait)} min."
    )


async def charge(email: Optional[str], tags: Collection[str], seconds: float) -> None:
    """Take ``seconds`` of runtime out of a user's budget."""
    runtime = await limit(email, tags)
    if runtime is None:
        return
    minutes, per_minutes = runtime
    try:
        # One transaction. Replicas that finish a user's requests together would
        # otherwise each start from the old value, and all but one charge is lost.
        async with RedisProvider.async_client.pipeline() as pipe:
            # Full at most: a budget is never counted from further back than Y.
            pipe.zadd(BUDGET_KEY, {email: time.time() - per_minutes * 60}, gt=True)
            pipe.zincrby(BUDGET_KEY, seconds * per_minutes / minutes, email)
            await pipe.execute()
    except Exception as error:
        # The request already has its answer; raising here would send it an
        # error too. A lost charge only undercounts.
        logger.warning(f"runtime charge lost: {type(error).__name__}: {error}")
