"""Failover rules of the RPC layer, against stub JSON-RPC servers. No node or database needed."""

import json
import threading
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import chain
from app.chain import REFUSALS_BEFORE_REST, Endpoints, RpcUnavailable, is_range_error


class StubNode:
    """Answers eth_blockNumber with `head`, or fails the way it is told to."""

    def __init__(self, head: int) -> None:
        self.head = head
        self.http_status: int | None = None
        self.retry_after: str | None = None
        self.rpc_error: dict | None = None
        self.calls = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                request = json.loads(self.rfile.read(int(self.headers["content-length"])))
                outer.calls += 1
                if outer.http_status is not None:
                    self.send_response(outer.http_status)
                    if outer.retry_after is not None:
                        self.send_header("Retry-After", outer.retry_after)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                reply = {"jsonrpc": "2.0", "id": request["id"]}
                if outer.rpc_error is not None:
                    reply["error"] = outer.rpc_error
                else:
                    reply["result"] = hex(outer.head)
                payload = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def nodes():
    primary, backup = StubNode(head=100), StubNode(head=99)
    yield primary, backup
    primary.close()
    backup.close()


@pytest.fixture
def clock(monkeypatch):
    """Lets a test move time forward without sleeping."""
    now = [1000.0]
    monkeypatch.setattr(chain.time, "monotonic", lambda: now[0])
    return now


def head(endpoints: Endpoints) -> int:
    return endpoints.call(lambda w3: w3.eth.block_number)


def test_a_down_primary_rests_and_traffic_goes_to_the_backup(nodes, clock):
    primary, backup = nodes
    endpoints = Endpoints([primary.url, backup.url])
    primary.http_status = 503

    assert head(endpoints) == 99
    primary.http_status = None
    assert head(endpoints) == 99  # Still resting, so the backup answers.
    assert primary.calls == 1

    clock[0] += 61
    assert head(endpoints) == 100


def test_one_refused_call_does_not_rest_a_working_primary(nodes, clock):
    # A node that answers with a JSON-RPC error is up, for example asked for a block that a
    # reorg just removed, or for state it has pruned. Only that call should go elsewhere.
    primary, backup = nodes
    endpoints = Endpoints([primary.url, backup.url])
    primary.rpc_error = {"code": -32000, "message": "missing trie node"}

    assert head(endpoints) == 99
    primary.rpc_error = None
    assert head(endpoints) == 100


def test_a_primary_that_keeps_refusing_is_rested(nodes, clock):
    primary, backup = nodes
    endpoints = Endpoints([primary.url, backup.url])
    primary.rpc_error = {"code": -32000, "message": "header not found"}

    for _ in range(REFUSALS_BEFORE_REST):
        assert head(endpoints) == 99
    calls = primary.calls
    assert head(endpoints) == 99
    assert primary.calls == calls  # Resting now: not even tried while the backup works.


def test_a_success_resets_the_refusal_count(nodes, clock):
    primary, backup = nodes
    endpoints = Endpoints([primary.url, backup.url])

    for _ in range(3):
        primary.rpc_error = {"code": -32000, "message": "header not found"}
        for _ in range(REFUSALS_BEFORE_REST - 1):
            head(endpoints)
        primary.rpc_error = None
        assert head(endpoints) == 100


def test_a_json_rpc_rate_limit_rests_the_endpoint_at_once(nodes, clock):
    primary, backup = nodes
    endpoints = Endpoints([primary.url, backup.url])
    primary.rpc_error = {"code": 429, "message": "Your app has exceeded its throughput"}

    assert head(endpoints) == 99
    primary.rpc_error = None
    assert head(endpoints) == 99
    assert primary.calls == 1


def test_retry_after_in_seconds_is_honoured(nodes, clock):
    primary, backup = nodes
    endpoints = Endpoints([primary.url, backup.url])
    primary.http_status, primary.retry_after = 429, "5"

    assert head(endpoints) == 99
    primary.http_status = None
    clock[0] += 4
    assert head(endpoints) == 99
    clock[0] += 2
    assert head(endpoints) == 100  # Sooner than the usual 60 second rest.


def test_retry_after_as_a_date_is_honoured(nodes, clock):
    primary, backup = nodes
    endpoints = Endpoints([primary.url, backup.url])
    when = datetime.now(UTC) + timedelta(seconds=120)
    primary.http_status, primary.retry_after = 429, format_datetime(when, usegmt=True)

    assert head(endpoints) == 99
    primary.http_status = None
    clock[0] += 90
    assert head(endpoints) == 99  # Past the usual rest, but not past the provider's date.
    clock[0] += 40
    assert head(endpoints) == 100


def test_an_endpoint_that_asked_us_to_wait_is_not_called_even_as_a_last_resort(clock):
    only = StubNode(head=7)
    try:
        endpoints = Endpoints([only.url])
        only.http_status, only.retry_after = 429, "30"

        with pytest.raises(RpcUnavailable):
            head(endpoints)
        with pytest.raises(RpcUnavailable, match="asked us to wait"):
            head(endpoints)
        assert only.calls == 1

        only.http_status = None
        clock[0] += 31
        assert head(endpoints) == 7
    finally:
        only.close()


def test_a_rested_endpoint_is_still_the_last_resort(clock):
    only = StubNode(head=7)
    try:
        endpoints = Endpoints([only.url])
        only.http_status = 503
        with pytest.raises(RpcUnavailable):
            head(endpoints)

        only.http_status = None
        assert head(endpoints) == 7
    finally:
        only.close()


def test_a_huge_retry_after_is_capped(nodes, clock):
    primary, backup = nodes
    endpoints = Endpoints([primary.url, backup.url])
    primary.http_status, primary.retry_after = 429, "86400"

    head(endpoints)
    primary.http_status = None
    clock[0] += chain.MAX_RETRY_AFTER_SECONDS + 1
    assert head(endpoints) == 100


def test_too_many_requests_is_not_a_log_range_error():
    assert not is_range_error("429 Too Many Requests")
    assert is_range_error("query returned more than 10000 results")
