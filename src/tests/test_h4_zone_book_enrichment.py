"""Tests for enrich_h4_zone_book_levels() (issue #1579): real order-book
levels captured for H4-zone brackets, via one batched request.

Covers:
- in-zone snapshots (either side's displayed ask in [75, 99]c) get their
  *_ask_levels/*_bid_levels/*_book_status populated
- out-of-zone snapshots are skipped entirely -- no fetch attempted, fields
  left untouched
- exactly one fetch_books_batch call regardless of how many brackets qualify
- yes_ask/no_ask/yes_price_raw/no_price_raw are never touched (additive only)
- top 5 levels per side, sorted ascending for asks / descending for bids
- any fetch failure -> book_status='error' for attempted sides, never raises
- a side already populated by another path (e.g. ENABLE_CLOB_ENRICHMENT) is
  left alone, not overwritten
"""
from src.strategy.scanner import enrich_h4_zone_book_levels


def _snap(ticker, yes_ask, no_ask, yes_token_id="yt", no_token_id="nt"):
    return {
        "ticker": ticker, "yes_ask": yes_ask, "no_ask": no_ask,
        "yes_price_raw": yes_ask / 100 if yes_ask is not None else None,
        "no_price_raw": no_ask / 100 if no_ask is not None else None,
        "yes_token_id": yes_token_id, "no_token_id": no_token_id,
        "yes_bid_levels": None, "yes_ask_levels": None,
        "no_bid_levels": None, "no_ask_levels": None,
        "yes_book_status": None, "no_book_status": None,
    }


def _book(asks, bids):
    return {"asks": asks, "bids": bids}


class TestInZonePopulatesLevels:
    def test_yes_side_in_zone_populates_both_sides_of_the_bracket(self):
        snap = _snap("TICK-A", yes_ask=85, no_ask=15)
        books = {
            "yt": _book(
                asks=[{"price": "0.85", "size": "10"}, {"price": "0.86", "size": "5"}],
                bids=[{"price": "0.84", "size": "7"}],
            ),
            "nt": _book(asks=[{"price": "0.16", "size": "3"}], bids=[{"price": "0.15", "size": "2"}]),
        }
        enrich_h4_zone_book_levels([snap], fetch_books_batch_fn=lambda ids: books)

        assert snap["yes_book_status"] == "ok"
        assert snap["yes_ask_levels"] == [{"price": 0.85, "size": 10.0}, {"price": 0.86, "size": 5.0}]
        assert snap["yes_bid_levels"] == [{"price": 0.84, "size": 7.0}]
        assert snap["no_book_status"] == "ok"
        assert snap["no_ask_levels"] == [{"price": 0.16, "size": 3.0}]

    def test_additive_only_never_touches_ask_or_price_raw_fields(self):
        snap = _snap("TICK-A", yes_ask=85, no_ask=15)
        books = {"yt": _book([{"price": "0.85", "size": "1"}], []), "nt": _book([], [])}
        enrich_h4_zone_book_levels([snap], fetch_books_batch_fn=lambda ids: books)

        assert snap["yes_ask"] == 85
        assert snap["no_ask"] == 15
        assert snap["yes_price_raw"] == 0.85
        assert snap["no_price_raw"] == 0.15

    def test_ask_levels_sorted_ascending_bid_levels_sorted_descending(self):
        snap = _snap("TICK-A", yes_ask=90, no_ask=10)
        # Deliberately out-of-order input -- asks are NOT guaranteed sorted.
        books = {
            "yt": _book(
                asks=[{"price": "0.94", "size": "1"}, {"price": "0.91", "size": "2"}, {"price": "0.92", "size": "3"}],
                bids=[{"price": "0.80", "size": "1"}, {"price": "0.90", "size": "2"}, {"price": "0.85", "size": "3"}],
            ),
            "nt": _book([], []),
        }
        enrich_h4_zone_book_levels([snap], fetch_books_batch_fn=lambda ids: books)

        ask_prices = [lv["price"] for lv in snap["yes_ask_levels"]]
        bid_prices = [lv["price"] for lv in snap["yes_bid_levels"]]
        assert ask_prices == sorted(ask_prices)          # ascending -- best (lowest) first
        assert bid_prices == sorted(bid_prices, reverse=True)  # descending -- best (highest) first

    def test_top_5_levels_per_side_not_3(self):
        snap = _snap("TICK-A", yes_ask=85, no_ask=15)
        asks = [{"price": f"0.{80 + i}", "size": "1"} for i in range(8)]
        books = {"yt": _book(asks, []), "nt": _book([], [])}
        enrich_h4_zone_book_levels([snap], fetch_books_batch_fn=lambda ids: books)
        assert len(snap["yes_ask_levels"]) == 5

    def test_either_side_in_zone_is_sufficient_no_side_in_zone_is_skipped(self):
        in_zone_via_no = _snap("TICK-B", yes_ask=20, no_ask=80)
        out_of_zone = _snap("TICK-C", yes_ask=50, no_ask=50)
        calls = []

        def _fetch(ids):
            calls.append(list(ids))
            return {tid: _book([], []) for tid in ids}

        enrich_h4_zone_book_levels([in_zone_via_no, out_of_zone], fetch_books_batch_fn=_fetch)

        assert in_zone_via_no["yes_book_status"] == "empty"
        assert out_of_zone["yes_book_status"] is None
        assert out_of_zone["yes_ask_levels"] is None
        # Only the in-zone bracket's tokens were ever requested.
        assert set(calls[0]) == {"yt", "nt"}


class TestOutOfZoneSkippedEntirely:
    def test_no_fetch_called_when_nothing_qualifies(self):
        snap = _snap("TICK-A", yes_ask=50, no_ask=50)
        called = {"n": 0}

        def _fetch(ids):
            called["n"] += 1
            return {}

        enrich_h4_zone_book_levels([snap], fetch_books_batch_fn=_fetch)
        assert called["n"] == 0
        assert snap["yes_book_status"] is None
        assert snap["yes_ask_levels"] is None

    def test_empty_snapshot_list_is_a_noop(self):
        enrich_h4_zone_book_levels([], fetch_books_batch_fn=lambda ids: {"should": "never run"})


class TestOneBatchedCallRegardlessOfCount:
    def test_exactly_one_fetch_call_for_many_qualifying_brackets(self):
        snaps = [_snap(f"TICK-{i}", yes_ask=85, no_ask=15, yes_token_id=f"yt{i}", no_token_id=f"nt{i}")
                 for i in range(10)]
        calls = {"n": 0}

        def _fetch(ids):
            calls["n"] += 1
            return {tid: _book([], []) for tid in ids}

        enrich_h4_zone_book_levels(snaps, fetch_books_batch_fn=_fetch)
        assert calls["n"] == 1
        assert all(s["yes_book_status"] == "empty" for s in snaps)


class TestFetchFailureNeverRaises:
    def test_fetch_fn_raising_sets_error_status_and_continues(self):
        snap = _snap("TICK-A", yes_ask=85, no_ask=15)

        def _boom(ids):
            raise RuntimeError("CLOB unreachable")

        enrich_h4_zone_book_levels([snap], fetch_books_batch_fn=_boom)  # must not raise
        assert snap["yes_book_status"] == "error"
        assert snap["no_book_status"] == "error"
        assert snap["yes_ask_levels"] is None

    def test_missing_token_in_batch_result_sets_error_status(self):
        snap = _snap("TICK-A", yes_ask=85, no_ask=15)
        enrich_h4_zone_book_levels([snap], fetch_books_batch_fn=lambda ids: {})
        assert snap["yes_book_status"] == "error"
        assert snap["no_book_status"] == "error"

    def test_malformed_book_without_bids_or_asks_keys_sets_error_status(self):
        snap = _snap("TICK-A", yes_ask=85, no_ask=15)
        books = {"yt": {"unexpected": "shape"}, "nt": {"unexpected": "shape"}}
        enrich_h4_zone_book_levels([snap], fetch_books_batch_fn=lambda ids: books)
        assert snap["yes_book_status"] == "error"


class TestDoesNotOverwriteAlreadyPopulatedSide:
    def test_a_side_with_an_existing_book_status_is_left_alone(self):
        snap = _snap("TICK-A", yes_ask=85, no_ask=15)
        snap["yes_book_status"] = "ok"  # already populated by another path
        snap["yes_ask_levels"] = [{"price": 0.99, "size": 1.0}]
        called = {"n": 0}

        def _fetch(ids):
            called["n"] += 1
            # Only the NO side's token should ever be requested.
            assert ids == ["nt"]
            return {"nt": _book([], [])}

        enrich_h4_zone_book_levels([snap], fetch_books_batch_fn=_fetch)

        assert snap["yes_book_status"] == "ok"               # untouched
        assert snap["yes_ask_levels"] == [{"price": 0.99, "size": 1.0}]  # untouched
        assert snap["no_book_status"] == "empty"              # filled in
        assert called["n"] == 1


class TestNoTokenIdSkipsThatSide:
    def test_missing_token_id_for_a_side_is_never_a_fetch_target(self):
        snap = _snap("TICK-A", yes_ask=85, no_ask=15, no_token_id=None)

        def _fetch(ids):
            assert ids == ["yt"]
            return {"yt": _book([], [])}

        enrich_h4_zone_book_levels([snap], fetch_books_batch_fn=_fetch)
        assert snap["yes_book_status"] == "empty"
        assert snap["no_book_status"] is None
