"""Tests for enrich_candidate_entry_book_levels() (issue #1595): a real
order-book read of the side actually entered, for every shadow/live
candidate a poll produces -- at any displayed price, not just the H4 band
enrich_h4_zone_book_levels() (#1579) is bounded to.

Covers:
- an out-of-band candidate (displayed price outside 75-99c) still gets its
  bought side's real ask stored
- a NO candidate gets the NO side's real ask, not the YES side's (the #737
  class of bug)
- a failed/raising batch fetch -> entry_book_status='error',
  real_ask_cents stays None, and the function never raises
- exactly one fetch_books_batch call regardless of how many candidates
  qualify, and zero calls when there are none
- a candidate with no token id for the entered side is never a fetch
  target and is marked 'error' without a fetch
- only real_ask_cents/entry_book_status are ever set -- price_cents,
  edge_cents, confidence and every other Candidate field are untouched
"""
from src.model.envelope import Bracket
from src.strategy.scanner import Candidate, enrich_candidate_entry_book_levels


def _bracket(ticker="TICK-A", yes_ask=20, no_ask=80, yes_token_id="yt", no_token_id="nt"):
    return Bracket(
        ticker=ticker, low_f=81.0, high_f=83.0,
        yes_ask_cents=yes_ask, yes_ask_size=10,
        no_ask_cents=no_ask, no_ask_size=10,
        yes_token_id=yes_token_id, no_token_id=no_token_id,
    )


def _candidate(side="YES", bracket=None, shadow=True):
    bracket = bracket or _bracket()
    price_cents = bracket.yes_ask_cents if side == "YES" else bracket.no_ask_cents
    return Candidate(
        station="KORD", bracket=bracket, side=side, edge_cents=20.0,
        price_cents=price_cents, confidence=0.9, p_yes=0.9 if side == "YES" else 0.1,
        ev_yes=10.0, ev_no=10.0, minutes_to_settlement=120.0, market={},
        shadow=shadow,
    )


def _book(asks, bids=None):
    return {"asks": asks, "bids": bids or []}


class TestOutOfBandCandidateStillGetsRealAsk:
    def test_displayed_price_outside_h4_band_still_captured(self):
        # yes_ask=20c is well outside the [75, 99] H4 zone.
        cand = _candidate(side="YES", bracket=_bracket(yes_ask=20, no_ask=80))
        books = {"yt": _book([{"price": "0.23", "size": "5"}])}

        enrich_candidate_entry_book_levels([cand], fetch_books_batch_fn=lambda ids: books)

        assert cand.entry_book_status == "ok"
        assert cand.real_ask_cents == 23.0


class TestNoSideGetsNoSidesAsk:
    def test_no_candidate_stores_no_side_ask_not_yes_side(self):
        bracket = _bracket(yes_ask=20, no_ask=80, yes_token_id="yt", no_token_id="nt")
        cand = _candidate(side="NO", bracket=bracket)
        books = {
            "yt": _book([{"price": "0.22", "size": "1"}]),   # YES side -- must NOT be used
            "nt": _book([{"price": "0.85", "size": "1"}]),   # NO side -- must be used
        }
        calls = []

        def _fetch(ids):
            calls.append(list(ids))
            return books

        enrich_candidate_entry_book_levels([cand], fetch_books_batch_fn=_fetch)

        assert cand.real_ask_cents == 85.0
        assert cand.entry_book_status == "ok"
        # Only the NO side's token was ever requested for this candidate.
        assert calls == [["nt"]]


class TestFetchFailureNeverRaises:
    def test_fetch_fn_raising_sets_error_and_leaves_real_ask_none(self):
        cand = _candidate(side="YES")

        def _boom(ids):
            raise RuntimeError("CLOB unreachable")

        enrich_candidate_entry_book_levels([cand], fetch_books_batch_fn=_boom)  # must not raise

        assert cand.entry_book_status == "error"
        assert cand.real_ask_cents is None

    def test_missing_token_in_batch_result_sets_error_status(self):
        cand = _candidate(side="YES")
        enrich_candidate_entry_book_levels([cand], fetch_books_batch_fn=lambda ids: {})
        assert cand.entry_book_status == "error"
        assert cand.real_ask_cents is None

    def test_malformed_book_without_bids_or_asks_keys_sets_error_status(self):
        cand = _candidate(side="YES")
        books = {"yt": {"unexpected": "shape"}}
        enrich_candidate_entry_book_levels([cand], fetch_books_batch_fn=lambda ids: books)
        assert cand.entry_book_status == "error"

    def test_empty_book_sets_empty_status_not_error(self):
        cand = _candidate(side="YES")
        books = {"yt": _book([], [])}
        enrich_candidate_entry_book_levels([cand], fetch_books_batch_fn=lambda ids: books)
        assert cand.entry_book_status == "empty"
        assert cand.real_ask_cents is None


class TestNoTokenIdNeverFetchTarget:
    def test_missing_token_id_sets_error_without_a_fetch(self):
        bracket = _bracket(yes_token_id=None)
        cand = _candidate(side="YES", bracket=bracket)
        called = {"n": 0}

        def _fetch(ids):
            called["n"] += 1
            return {}

        enrich_candidate_entry_book_levels([cand], fetch_books_batch_fn=_fetch)

        assert cand.entry_book_status == "error"
        assert cand.real_ask_cents is None
        assert called["n"] == 0


class TestAtMostOneExtraFetchCall:
    def test_exactly_one_fetch_call_for_many_candidates(self):
        candidates = [
            _candidate(side="YES", bracket=_bracket(ticker=f"TICK-{i}", yes_token_id=f"yt{i}", no_token_id=f"nt{i}"))
            for i in range(10)
        ]
        calls = {"n": 0}

        def _fetch(ids):
            calls["n"] += 1
            return {tid: _book([{"price": "0.5", "size": "1"}]) for tid in ids}

        enrich_candidate_entry_book_levels(candidates, fetch_books_batch_fn=_fetch)

        assert calls["n"] == 1
        assert all(c.entry_book_status == "ok" for c in candidates)

    def test_no_fetch_called_for_empty_candidate_list(self):
        called = {"n": 0}

        def _fetch(ids):
            called["n"] += 1
            return {}

        enrich_candidate_entry_book_levels([], fetch_books_batch_fn=_fetch)
        assert called["n"] == 0

    def test_dedupes_token_ids_across_candidates(self):
        """Two candidates sharing the same token id must only appear once
        in the batched request."""
        bracket = _bracket(yes_token_id="yt-shared")
        cands = [_candidate(side="YES", bracket=bracket) for _ in range(3)]
        calls = []

        def _fetch(ids):
            calls.append(list(ids))
            return {"yt-shared": _book([{"price": "0.5", "size": "1"}])}

        enrich_candidate_entry_book_levels(cands, fetch_books_batch_fn=_fetch)

        assert calls == [["yt-shared"]]
        assert all(c.real_ask_cents == 50.0 for c in cands)


class TestAdditiveOnly:
    def test_only_real_ask_fields_are_mutated(self):
        cand = _candidate(side="YES")
        before = dict(
            price_cents=cand.price_cents, edge_cents=cand.edge_cents,
            confidence=cand.confidence, p_yes=cand.p_yes,
        )
        books = {"yt": _book([{"price": "0.99", "size": "1"}])}

        enrich_candidate_entry_book_levels([cand], fetch_books_batch_fn=lambda ids: books)

        assert cand.price_cents == before["price_cents"]
        assert cand.edge_cents == before["edge_cents"]
        assert cand.confidence == before["confidence"]
        assert cand.p_yes == before["p_yes"]
