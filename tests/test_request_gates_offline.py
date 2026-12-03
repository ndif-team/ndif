"""``POST /request`` runs its gates as dependencies, in order, before the handler.

A gate that refuses once the caller is known leaves the request in ERROR, logged
like any other request's. No Redis, no Postgres: auth is off, so a request keeps
the ``email`` it sent.
"""

import logging
import time

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("boto3", reason="the API imports the object store provider")

from ndif.common.schema.request import BackendRequestModel
from ndif.common.telemetry import stamp
from ndif.services.api import app as api
from ndif.services.api import auth, versioning

USER = "a@example.edu"


class Redis:
    """A live dispatcher, a limit of 10 minutes every 60, and ``USER`` overdrawn."""

    values = {"ray:connected": "1", "runtime_limit": "10/60"}

    async def get(self, key):
        return self.values.get(key)

    async def zscore(self, key, member):
        return time.time() + 600 if member == USER else None


@pytest.fixture
def post(monkeypatch):
    monkeypatch.setattr(api.RedisProvider, "async_client", Redis(), raising=False)
    monkeypatch.setattr(versioning, "MIN_NNSIGHT_VERSION", "0.8.0")

    def post(nnsight_version):
        return TestClient(api.app).post(
            "/request",
            data={"data": BackendRequestModel(model_key="m", email=USER).model_dump_json()},
            files={"blob": b""},
            headers={"nnsight-version": nnsight_version},
        )

    return post


def logged(caplog):
    """The records of the request's own lifecycle."""
    return [record for record in caplog.records if record.name == "ndif.request"]


def test_a_client_below_the_minimum_is_turned_away_before_its_key_is_checked(
    post, monkeypatch, caplog
):
    async def verify(api_key):
        raise AssertionError("the key was checked")

    monkeypatch.setattr(auth, "verify_api_key", verify)
    with caplog.at_level(logging.INFO, logger="ndif.request"):
        response = post("0.7.0")

    assert response.status_code == 400
    assert "below the minimum supported 0.8.0" in response.json()["detail"]
    # No caller yet, so no request to log.
    assert not logged(caplog)


def test_a_caller_who_is_out_of_runtime_is_refused_and_the_request_logged(post, caplog):
    caplog.handler.addFilter(stamp)
    with caplog.at_level(logging.INFO, logger="ndif.request"):
        response = post("0.8.0")

    assert response.status_code == 429
    assert response.json()["detail"].startswith("Runtime limit reached")

    (record,) = logged(caplog)
    assert record.getMessage() == response.json()["detail"]
    assert (record.email, record.stage) == (USER, "error")
