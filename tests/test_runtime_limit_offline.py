"""The runtime limit, offline: no Redis, no Postgres, no Ray cluster.

The API refuses a user who is out of runtime and reports their limit; a replica
refuses the requests that were already queued and charges the ones it runs.
"""

import asyncio
import time
import types

import pytest
from fastapi import HTTPException

pytest.importorskip("ray", reason="the replica imports Ray's exception classes")
pytest.importorskip("boto3", reason="the API imports the object store provider")

from ndif.common import runtime_limit
from ndif.common.schema import Status
from ndif.common.schema.request import BackendRequestModel
from ndif.services.api import app as api
from ndif.services.api import auth
from ndif.services.ray.queue import replica

USER = "a@example.edu"
MINUTE = 60


class Redis:
    """The key ``runtime_limit``, the sorted set ``runtime``, and its own pipeline."""

    def __init__(self):
        self.limit = "10/60"
        self.scores = {}

    def set(self, key, value):
        self.limit = value

    async def get(self, key):
        return self.limit

    async def zscore(self, key, member):
        return self.scores.get(member)

    def pipeline(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *error):
        return None

    def zadd(self, key, mapping, gt):
        for member, score in mapping.items():
            self.scores[member] = max(score, self.scores.get(member, score))

    def zincrby(self, key, amount, member):
        self.scores[member] += amount

    async def execute(self):
        return None


@pytest.fixture(autouse=True)
def redis(monkeypatch):
    """A Redis that holds a limit of 10 minutes every 60, and no budgets."""
    redis = Redis()
    monkeypatch.setattr(runtime_limit.RedisProvider, "async_client", redis, raising=False)
    monkeypatch.setattr(runtime_limit.RedisProvider, "sync_client", redis, raising=False)
    return redis


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """A clock the test moves: ``clock.now += seconds``."""
    clock = types.SimpleNamespace(now=1_000_000.0)
    monkeypatch.setattr(time, "time", lambda: clock.now)
    return clock


def limit(email=USER, tags=()):
    return asyncio.run(runtime_limit.limit(email, tags))


def remaining(email=USER):
    return asyncio.run(runtime_limit.budget(email, ()))["remaining_minutes"]


def refusal(email=USER):
    return asyncio.run(runtime_limit.refusal(email, ()))


def run(seconds, email=USER):
    asyncio.run(runtime_limit.charge(email, (), seconds))


class TestTheLimit:
    def test_the_key_in_redis(self, redis):
        assert limit() == (10, 60)
        assert limit(tags={"priority"}) == (10, 60)

        redis.limit = "30/120"
        assert limit() == (30, 120)

    @pytest.mark.parametrize("text", [None, "none", "10", "10/60/5", "ten/60", "0/60", "10/-1"])
    def test_no_key_or_what_is_not_a_limit_is_no_limit(self, redis, text):
        redis.limit = text
        assert limit() is None

    def test_the_api_writes_its_default_as_it_starts(self, redis, monkeypatch):
        monkeypatch.setenv("NDIF_RUNTIME_LIMIT", "5/30")
        runtime_limit.set_default()
        assert limit() == (5, 30)

    def test_with_no_default_the_key_is_left_alone(self, redis, monkeypatch):
        monkeypatch.delenv("NDIF_RUNTIME_LIMIT", raising=False)
        runtime_limit.set_default()
        assert limit() == (10, 60)

    def test_a_default_redis_refuses_does_not_stop_the_api(self, redis, monkeypatch):
        def unreachable(key, value):
            raise ConnectionError("Redis is not up")

        monkeypatch.setenv("NDIF_RUNTIME_LIMIT", "5/30")
        monkeypatch.setattr(redis, "set", unreachable)
        runtime_limit.set_default()

    def test_none_for_a_user_tagged_unlimited(self):
        assert limit(tags={"priority", "unlimited"}) is None

    def test_none_for_a_request_with_no_user(self):
        assert limit(email=None) is None


class TestTheBudget:
    def test_a_new_user_has_a_full_budget(self):
        assert remaining() == 10
        assert refusal() is None

    def test_a_user_who_overdraws_is_refused_until_it_is_paid_back(self, clock):
        run(11 * MINUTE)

        # One minute over, paid back at 10 minutes per 60.
        assert remaining() == pytest.approx(-1)
        assert refusal() == (
            "Runtime limit reached: your account gets 10 min of model runtime "
            "every 60 min. Try again in 6 min."
        )
        clock.now += 6 * MINUTE
        assert refusal() is None

    def test_runs_at_once_add_up(self):
        for _ in range(3):
            run(4 * MINUTE)
        assert refusal() is not None

    def test_an_idle_user_does_not_save_up_more_than_a_full_budget(self, clock):
        run(1 * MINUTE)
        clock.now += 24 * 60 * MINUTE
        assert remaining() == 10

        run(11 * MINUTE)
        assert "Try again in 6 min" in refusal()

    def test_users_have_separate_budgets(self):
        run(11 * MINUTE)
        assert refusal(email="b@example.edu") is None

    def test_no_limit_is_never_counted(self, redis):
        redis.limit = None
        run(11 * MINUTE)
        assert refusal() is None
        assert redis.scores == {}

    def test_a_charge_redis_refuses_is_dropped(self, redis, monkeypatch):
        def unreachable(*args, **kwargs):
            raise ConnectionError("Redis went away")

        monkeypatch.setattr(redis, "zadd", unreachable)
        run(11 * MINUTE)
        assert refusal() is None


class TestTheReplica:
    """``Replica.dispatch`` with the actor and the response channel replaced."""

    @pytest.fixture
    def dispatch(self, clock, monkeypatch):
        ran, responses = [], []

        async def actor_run(request):
            ran.append(request)
            clock.now += 11 * MINUTE

        async def arespond(self, status, description=""):
            responses.append((status, description))

        handle = types.SimpleNamespace(run=types.SimpleNamespace(remote=actor_run))
        monkeypatch.setattr(replica, "model_handle", lambda *key: handle)
        monkeypatch.setattr(BackendRequestModel, "arespond", arespond)
        worker = replica.Replica("m", "r", types.SimpleNamespace(queue=None))

        def dispatch():
            asyncio.run(worker.dispatch(BackendRequestModel(model_key="m", email=USER)))
            return ran, responses

        return dispatch

    def test_a_run_is_charged_the_time_it_took(self, dispatch):
        dispatch()
        assert "Try again in 6 min" in refusal()

    def test_a_refused_request_is_errored_and_never_reaches_the_actor(self, dispatch):
        dispatch()
        ran, responses = dispatch()

        assert len(ran) == 1
        status, description = responses[-1]
        assert status == Status.ERROR and description.startswith("Runtime limit reached")


class TestTheAPI:
    def test_request_refuses_a_user_who_is_out_of_runtime(self):
        run(11 * MINUTE)

        with pytest.raises(HTTPException) as raised:
            asyncio.run(api.require_runtime(BackendRequestModel(model_key="m", email=USER)))

        assert raised.value.status_code == 429
        assert raised.value.detail.startswith("Runtime limit reached")

    def test_whoami_reports_the_limit_and_what_is_left(self, monkeypatch):
        async def verify(api_key):
            return auth.Identity(key_id="k", user_id="u", email=USER)

        monkeypatch.setattr(api, "verify_api_key", verify)
        run(4 * MINUTE)

        assert asyncio.run(api.whoami(api_key="k"))["runtime_limit"] == {
            "minutes": 10,
            "per_minutes": 60,
            "remaining_minutes": pytest.approx(6),
        }
