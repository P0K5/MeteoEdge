"""Tests for src/http_client.py's per-thread client reuse (issue #1605).

Context: a memray capture showed 87% of all allocations in the live bot came
from `ssl.create_default_context`, reached through `httpx.Client.__init__` --
`fetch()` built a brand new `httpx.Client` (and TLS context) on every single
call. `get_client()` now returns one long-lived `httpx.Client` per thread
instead.

Covers:
- fetch() called twice on one thread reuses the same client (no second
  httpx.Client constructed).
- Two different threads get two different clients.
- A transport-level error resets the thread's client so the next call
  builds a fresh one.
- Retry/backoff on 429/503 still works through the shared client.
"""
import threading
from unittest.mock import patch

import httpx
import pytest

from src import http_client
from src.http_client import fetch, get_client, _reset_client

# Captured before any test patches "src.http_client.httpx.Client" -- that
# patch target is the real httpx module's Client attribute (http_client.py
# just holds a reference to the httpx module), so a factory that calls
# "httpx.Client(...)" from inside the patch would recurse into itself.
_REAL_HTTPX_CLIENT = httpx.Client


@pytest.fixture(autouse=True)
def _clean_thread_local():
    """Each test starts and ends with no client stashed on the current
    thread, so client objects (and their live connection pools) never leak
    between tests."""
    http_client._thread_local.client = None
    yield
    client = getattr(http_client._thread_local, "client", None)
    if client is not None:
        try:
            client.close()
        except Exception:
            pass
    http_client._thread_local.client = None


@pytest.fixture(autouse=True)
def _no_rate_limit_wait():
    """fetch() rate-limits per domain via a real time.sleep(); tests reuse a
    handful of domains across calls, so stub the wait out to keep this file
    fast and deterministic without touching the retry/backoff logic under
    test."""
    with patch.object(http_client._limiter, "wait", return_value=None):
        yield


def _mock_transport(responses):
    """httpx.MockTransport that returns *responses* in order, one per call."""
    remaining = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        if not remaining:
            raise AssertionError("mock transport ran out of queued responses")
        return remaining.pop(0)

    return httpx.MockTransport(handler)


def _ok_response(text="ok"):
    return httpx.Response(200, text=text, request=httpx.Request("GET", "http://example.test/"))


class TestGetClientPerThread:
    def test_same_thread_reuses_the_same_client(self):
        c1 = get_client()
        c2 = get_client()
        assert c1 is c2
        c1.close()

    def test_different_threads_get_different_clients(self):
        clients: dict = {}

        def _capture(name):
            clients[name] = get_client()

        t1 = threading.Thread(target=_capture, args=("t1",))
        t2 = threading.Thread(target=_capture, args=("t2",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert clients["t1"] is not clients["t2"]
        for c in clients.values():
            c.close()


class TestFetchReusesClient:
    def test_fetch_twice_on_one_thread_builds_only_one_client(self):
        transport = _mock_transport([_ok_response("a"), _ok_response("b")])
        real_client_cls = httpx.Client
        construction_count = {"n": 0}

        def _counting_client(*args, **kwargs):
            construction_count["n"] += 1
            kwargs["transport"] = transport
            return real_client_cls(*args, **kwargs)

        with patch("src.http_client.httpx.Client", side_effect=_counting_client):
            r1 = fetch("http://example.test/a")
            r2 = fetch("http://example.test/b")

        assert construction_count["n"] == 1, "a second fetch() call must reuse the thread's client"
        assert r1.text == "a"
        assert r2.text == "b"


class TestClientReplacedAfterTransportError:
    def test_reset_client_drops_and_closes_the_current_client(self):
        client = get_client()
        with patch.object(client, "close") as mock_close:
            _reset_client()
            mock_close.assert_called_once()
        assert get_client() is not client

    def test_connect_error_triggers_a_fresh_client_on_retry(self):
        """A ConnectError on attempt 1 must reset the client; the request
        succeeds on attempt 2 using a newly-built client, and failure
        behaviour seen by the caller (eventual success) is unchanged."""
        first_client_id = id(get_client())

        transport_calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            transport_calls["n"] += 1
            if transport_calls["n"] == 1:
                raise httpx.ConnectError("boom", request=request)
            return _ok_response("recovered")

        http_client._thread_local.client = None

        def _client_factory(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return _REAL_HTTPX_CLIENT(*args, **kwargs)

        with patch("src.http_client.httpx.Client", side_effect=_client_factory):
            with patch("src.http_client.time.sleep", return_value=None):
                resp = fetch("http://example.test/retry")

        assert resp.text == "recovered"
        assert transport_calls["n"] == 2
        assert first_client_id != id(get_client())


class TestRetryBackoffStillWorksWithSharedClient:
    def test_429_then_200_returns_the_success_response(self):
        responses = [
            httpx.Response(
                429, headers={"Retry-After": "0"},
                request=httpx.Request("GET", "http://example.test/rl"),
            ),
            _ok_response("finally"),
        ]
        transport = _mock_transport(responses)

        def _client_factory(*args, **kwargs):
            kwargs["transport"] = transport
            return _REAL_HTTPX_CLIENT(*args, **kwargs)

        with (
            patch("src.http_client.httpx.Client", side_effect=_client_factory),
            patch("src.http_client.time.sleep", return_value=None),
        ):
            resp = fetch("http://example.test/rl")

        assert resp.status_code == 200
        assert resp.text == "finally"

    def test_exhausted_retries_raises_last_exception(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("always down", request=request)

        transport = httpx.MockTransport(handler)

        def _client_factory(*args, **kwargs):
            kwargs["transport"] = transport
            return _REAL_HTTPX_CLIENT(*args, **kwargs)

        with (
            patch("src.http_client.httpx.Client", side_effect=_client_factory),
            patch("src.http_client.time.sleep", return_value=None),
        ):
            with pytest.raises(httpx.ConnectError):
                fetch("http://example.test/down", max_retries=2)
