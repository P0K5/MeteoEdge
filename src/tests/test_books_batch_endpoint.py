"""Tests for fetch_books_batch() -- the single batched POST /books call
(issue #1579), distinct from fetch_orderbooks_batch()'s N individual GET
/book requests (covered by test_batch_clob.py).

Covers:
- empty input -> {}
- exactly one HTTP call made regardless of token count
- response matched back to token_id via asset_id/token_id field, or
  positionally when the response carries no id field
- any failure (raised exception, non-2xx, malformed response) -> {} for
  every token, never raises

Issue #1605: fetch_books_batch() now posts through the shared, per-thread
httpx.Client (src.http_client.get_client()) instead of a one-off
httpx.post() call, so these tests patch src.data.polymarket.get_client
rather than httpx.post directly.
"""
from unittest.mock import MagicMock, patch

from src.data.polymarket import fetch_books_batch


def _resp(json_value, status_ok=True):
    r = MagicMock()
    r.json.return_value = json_value
    if status_ok:
        r.raise_for_status.return_value = None
    else:
        r.raise_for_status.side_effect = RuntimeError("HTTP 500")
    return r


def _mock_client(post_return=None, post_side_effect=None):
    """Build a MagicMock standing in for the shared httpx.Client, with its
    .post() configured like the real fetch_books_batch() caller expects."""
    client = MagicMock()
    if post_side_effect is not None:
        client.post.side_effect = post_side_effect
    else:
        client.post.return_value = post_return
    return client


class TestEmptyInput:
    def test_empty_list_returns_empty_dict_without_a_call(self):
        with patch("src.data.polymarket.get_client") as mock_get_client:
            result = fetch_books_batch([])
        assert result == {}
        mock_get_client.assert_not_called()


class TestExactlyOneBatchedRequest:
    def test_one_post_call_regardless_of_token_count(self):
        books = [
            {"bids": [{"price": "0.80", "size": "10"}], "asks": [{"price": "0.85", "size": "5"}]},
            {"bids": [{"price": "0.10", "size": "4"}], "asks": [{"price": "0.15", "size": "3"}]},
        ]
        mock_client = _mock_client(post_return=_resp(books))
        with patch("src.data.polymarket.get_client", return_value=mock_client):
            result = fetch_books_batch(["tok-yes", "tok-no"])
        assert mock_client.post.call_count == 1
        assert result == {"tok-yes": books[0], "tok-no": books[1]}
        # Request body is a list of {"token_id": ...} dicts, request-order preserved.
        _, kwargs = mock_client.post.call_args
        assert kwargs["json"] == [{"token_id": "tok-yes"}, {"token_id": "tok-no"}]

    def test_deduplicates_token_ids_in_the_request_body(self):
        books = [{"bids": [], "asks": []}]
        mock_client = _mock_client(post_return=_resp(books))
        with patch("src.data.polymarket.get_client", return_value=mock_client):
            fetch_books_batch(["tok-X", "tok-X", "tok-X"])
        _, kwargs = mock_client.post.call_args
        assert kwargs["json"] == [{"token_id": "tok-X"}]

    def test_short_timeout_passed_through(self):
        mock_client = _mock_client(post_return=_resp([{"bids": [], "asks": []}]))
        with patch("src.data.polymarket.get_client", return_value=mock_client):
            fetch_books_batch(["tok-1"], timeout=2.5)
        _, kwargs = mock_client.post.call_args
        assert kwargs["timeout"] == 2.5

    def test_reuses_the_shared_client_not_a_one_off_post(self):
        """fetch_books_batch() must call get_client().post(...), never a
        module-level httpx.post() -- the whole point of issue #1605."""
        import httpx
        mock_client = _mock_client(post_return=_resp([{"bids": [], "asks": []}]))
        with (
            patch("src.data.polymarket.get_client", return_value=mock_client) as mock_get_client,
            patch("httpx.post") as mock_httpx_post,
        ):
            fetch_books_batch(["tok-1"])
        mock_get_client.assert_called_once()
        mock_httpx_post.assert_not_called()


class TestResponseMatching:
    def test_matches_by_asset_id_field_when_present(self):
        books = [
            {"asset_id": "tok-B", "bids": [], "asks": [{"price": "0.9", "size": "1"}]},
            {"asset_id": "tok-A", "bids": [{"price": "0.1", "size": "1"}], "asks": []},
        ]
        mock_client = _mock_client(post_return=_resp(books))
        with patch("src.data.polymarket.get_client", return_value=mock_client):
            result = fetch_books_batch(["tok-A", "tok-B"])
        # Response order is reversed vs request order -- asset_id wins over position.
        assert result["tok-A"] == books[1]
        assert result["tok-B"] == books[0]

    def test_falls_back_to_positional_match_without_an_id_field(self):
        books = [
            {"bids": [], "asks": [{"price": "0.94", "size": "54.25"}]},
            {"bids": [{"price": "0.05", "size": "1"}], "asks": []},
        ]
        mock_client = _mock_client(post_return=_resp(books))
        with patch("src.data.polymarket.get_client", return_value=mock_client):
            result = fetch_books_batch(["tok-yes", "tok-no"])
        assert result == {"tok-yes": books[0], "tok-no": books[1]}


class TestNeverRaises:
    def test_request_exception_returns_empty_dict(self):
        mock_client = _mock_client(post_side_effect=RuntimeError("network blip"))
        with patch("src.data.polymarket.get_client", return_value=mock_client):
            result = fetch_books_batch(["tok-1", "tok-2"])
        assert result == {}

    def test_non_2xx_status_returns_empty_dict(self):
        mock_client = _mock_client(post_return=_resp([], status_ok=False))
        with patch("src.data.polymarket.get_client", return_value=mock_client):
            result = fetch_books_batch(["tok-1"])
        assert result == {}

    def test_non_list_response_returns_empty_dict(self):
        mock_client = _mock_client(post_return=_resp({"not": "a list"}))
        with patch("src.data.polymarket.get_client", return_value=mock_client):
            result = fetch_books_batch(["tok-1"])
        assert result == {}

    def test_non_dict_items_in_response_are_skipped_not_raised(self):
        mock_client = _mock_client(post_return=_resp([None, "garbage"]))
        with patch("src.data.polymarket.get_client", return_value=mock_client):
            result = fetch_books_batch(["tok-1", "tok-2"])
        assert result == {}
