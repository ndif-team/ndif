"""A failed Influx flush is not printed to stderr.

The client library logs a failed batch at ERROR on a child logger whose level
its own constructor sets. With no handler on that logger's chain, Python's
last-resort handler prints the record to ``sys.stderr``.

Needs ``influxdb-client`` (the ``metrics`` extra): skips without it.
"""

from __future__ import annotations

import io
import logging
import sys

import pytest

pytest.importorskip("influxdb_client", reason="the metrics extra")

from ndif.common.providers.influx import InfluxProvider


def test_a_failed_flush_is_not_printed(monkeypatch):
    monkeypatch.setattr(InfluxProvider, "url", "http://127.0.0.1:9")
    monkeypatch.setattr(InfluxProvider, "enabled", True)
    monkeypatch.setattr(InfluxProvider, "client", None)
    monkeypatch.setattr(InfluxProvider, "write_api", None)
    # A Ray actor's root logger has no handlers; pytest's would take the record.
    monkeypatch.setattr(logging.root, "handlers", [])
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr)

    InfluxProvider.connect()
    try:
        logging.getLogger("influxdb_client.client.write_api").error(
            "The batch item wasn't processed successfully"
        )
    finally:
        InfluxProvider.disconnect()

    assert stderr.getvalue() == ""
