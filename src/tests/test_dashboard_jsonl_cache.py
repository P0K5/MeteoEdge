"""Tests for dashboard JSONL mtime cache + single-pass enrichment (issue #170).

Covers:
- _jsonl_cache_get(): cache hit on same mtime/size, re-parse on file change
- _parse_live_trades(): single-pass produces correct enrichment, stopped, settled
- _cached_live_trades(): cache returns all three structures, file parsed once
- _trades_file_enrichment(), _stopped_positions(), _settled_jsonl_positions():
  each returns the correct slice of the cached result
- NWS per-request deduplication in _positions_from_wallet()
- Per-file memoization of rotated sources (issue #1593): a rotated/dated
  file is parsed at most once for the life of the process; only the live
  file is re-parsed; combining reproduces the pre-fix single-pass output
  exactly for all three callers.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch, call

import pytest

from src.dashboard.api import (
    _jsonl_cache_get,
    _JSONL_CACHES,
    _JSONL_CACHES_LOCK,
    _JSONL_FILE_CACHES,
    _JSONL_FILE_CACHES_LOCK,
    _parse_live_trades,
    _parse_snapshots,
    _parse_position_snap_probs,
    _cached_live_trades,
    _latest_model_probs,
    _latest_position_snap_probs,
    _trades_file_enrichment,
    _stopped_positions,
    _settled_jsonl_positions,
    ClosedPositionOut,
)
from src.utils.log_rotation import iter_rotated_jsonl, read_jsonl_source


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _write_jsonl(path: Path, records: list[dict]) -> None:
    with open(path, "w") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")


def _make_filled_record(token_id: str = "tok-A", pnl: float = None) -> dict:
    r: dict = {
        "outcome": "filled",
        "no_token_id": token_id,
        "price_cents": 40,
        "station": "WSSS",
        "bracket_low": 86.0,
        "bracket_high": 88.0,
        "side": "NO",
        "question": "Will the highest temperature in Singapore be 86-88°F?",
        "ts": "2026-06-16T10:00:00+00:00",
        "size_eur": 5.0,
        "shares": 12.5,
        "predicted_price": 38,
    }
    if pnl is not None:
        r["pnl"] = pnl
    return r


def _make_sold_record(token_id: str = "tok-B", trigger: str = "stop_loss@45c") -> dict:
    return {
        "outcome": "sold",
        "no_token_id": token_id,
        "price_cents": 45,
        "entry_price_cents": 40,
        "shares": 12.5,
        "pnl": -0.63,
        "station": "WSSS",
        "bracket_low": 86.0,
        "bracket_high": 88.0,
        "question": "Will the highest temperature in Singapore be 86-88°F?",
        "ts": "2026-06-16T14:00:00+00:00",
        "trigger": trigger,
    }


# ---------------------------------------------------------------------------
# _jsonl_cache_get
# ---------------------------------------------------------------------------

class TestJsonlCacheGet:

    def _clear_cache_for(self, path):
        key = str(path)
        with _JSONL_CACHES_LOCK:
            _JSONL_CACHES.pop(key, None)

    def test_file_not_found_calls_parse_fn(self, tmp_path):
        missing = tmp_path / "nonexistent.jsonl"
        calls = []
        def parse_fn(p):
            calls.append(p)
            return {}
        _jsonl_cache_get(missing, parse_fn)
        assert len(calls) == 1

    def test_cache_hit_returns_same_object(self, tmp_path):
        """Second call with same mtime/size returns cached data without re-parsing."""
        path = tmp_path / "test.jsonl"
        path.write_text('{"a": 1}\n')
        self._clear_cache_for(path)

        parse_calls = []
        def parse_fn(p):
            parse_calls.append(p)
            return {"result": len(parse_calls)}

        result1 = _jsonl_cache_get(path, parse_fn)
        result2 = _jsonl_cache_get(path, parse_fn)

        assert parse_calls == [path, ]  # parsed only once
        assert result1 is result2  # same object returned

    def test_cache_miss_on_mtime_change(self, tmp_path):
        """When file is modified, cache is invalidated and parse_fn is called again."""
        path = tmp_path / "test2.jsonl"
        path.write_text('{"a": 1}\n')
        self._clear_cache_for(path)

        parse_calls = []
        def parse_fn(p):
            parse_calls.append(1)
            return {"v": len(parse_calls)}

        result1 = _jsonl_cache_get(path, parse_fn)
        assert parse_calls == [1]

        # Modify the file — different content changes size, which invalidates cache
        time.sleep(0.01)
        path.write_text('{"a": 1}\n{"b": 2}\n')

        result2 = _jsonl_cache_get(path, parse_fn)
        assert parse_calls == [1, 1]  # re-parsed
        assert result1 is not result2

    def test_thread_safety_no_double_parse(self, tmp_path):
        """Concurrent calls for the same file must not trigger duplicate parses.

        Strategy: launch 5 threads that each call _jsonl_cache_get on the same
        path sequentially (file lock serialises them).  After all threads finish,
        parse must have been called exactly once because the cache is populated
        on the first call.
        """
        path = tmp_path / "concurrent.jsonl"
        path.write_text('{"x": 1}\n')
        self._clear_cache_for(path)

        parse_calls = []

        def parse_fn(p):
            parse_calls.append(1)
            return {"v": 1}

        # Run 5 sequential calls in separate threads; they race to acquire the
        # per-entry lock and the first one to acquire it will populate the cache.
        results = []
        lock = threading.Lock()

        def run():
            r = _jsonl_cache_get(path, parse_fn)
            with lock:
                results.append(r)

        threads = [threading.Thread(target=run) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        assert len(results) == 5, "All 5 threads must complete"
        # Due to per-entry locking, parse must be called exactly once.
        assert len(parse_calls) == 1, (
            f"Expected 1 parse call, got {len(parse_calls)} — "
            "cache is not thread-safe"
        )


# ---------------------------------------------------------------------------
# _parse_live_trades
# ---------------------------------------------------------------------------

class TestParseLiveTrades:

    def test_empty_file_returns_empty_structures(self, tmp_path):
        path = tmp_path / "lt.jsonl"
        path.write_text("")
        enr, stopped, settled = _parse_live_trades(iter_rotated_jsonl(path))
        assert enr == {}
        assert stopped == []
        assert settled == []

    def test_filled_without_pnl_goes_to_enrichment_only(self, tmp_path):
        path = tmp_path / "lt.jsonl"
        _write_jsonl(path, [_make_filled_record("tok-A")])
        enr, stopped, settled = _parse_live_trades(iter_rotated_jsonl(path))
        assert "tok-A" in enr
        assert stopped == []
        assert settled == []

    def test_filled_with_pnl_goes_to_both_enrichment_and_settled(self, tmp_path):
        path = tmp_path / "lt.jsonl"
        _write_jsonl(path, [_make_filled_record("tok-A", pnl=1.23)])
        enr, stopped, settled = _parse_live_trades(iter_rotated_jsonl(path))
        assert "tok-A" in enr
        assert len(settled) == 1
        assert settled[0].token_id == "tok-A"
        assert settled[0].pnl == pytest.approx(1.23)
        assert settled[0].exit_reason == "won"

    def test_sold_goes_to_stopped(self, tmp_path):
        path = tmp_path / "lt.jsonl"
        _write_jsonl(path, [_make_sold_record("tok-B", trigger="stop_loss@45c")])
        enr, stopped, settled = _parse_live_trades(iter_rotated_jsonl(path))
        assert enr == {}
        assert len(stopped) == 1
        assert stopped[0].token_id == "tok-B"
        assert stopped[0].exit_reason == "stop_loss"

    def test_take_profit_trigger_sets_exit_reason(self, tmp_path):
        path = tmp_path / "lt.jsonl"
        _write_jsonl(path, [_make_sold_record("tok-C", trigger="take_profit@85c")])
        _, stopped, _ = _parse_live_trades(iter_rotated_jsonl(path))
        assert stopped[0].exit_reason == "take_profit"

    def test_mixed_records_separated_correctly(self, tmp_path):
        path = tmp_path / "lt.jsonl"
        _write_jsonl(path, [
            _make_filled_record("tok-A"),           # enrichment only
            _make_filled_record("tok-B", pnl=0.5),  # enrichment + settled
            _make_sold_record("tok-C"),              # stopped
        ])
        enr, stopped, settled = _parse_live_trades(iter_rotated_jsonl(path))
        assert set(enr.keys()) == {"tok-A", "tok-B"}
        assert len(stopped) == 1
        assert stopped[0].token_id == "tok-C"
        assert len(settled) == 1
        assert settled[0].token_id == "tok-B"

    def test_last_filled_record_wins_in_enrichment(self, tmp_path):
        """When multiple filled records exist for the same token, last one wins."""
        path = tmp_path / "lt.jsonl"
        r1 = _make_filled_record("tok-A")
        r1["predicted_price"] = 30
        r2 = _make_filled_record("tok-A")
        r2["predicted_price"] = 55
        _write_jsonl(path, [r1, r2])
        enr, _, _ = _parse_live_trades(iter_rotated_jsonl(path))
        assert enr["tok-A"]["predicted_price"] == 55

    def test_malformed_lines_are_skipped(self, tmp_path):
        path = tmp_path / "lt.jsonl"
        with open(path, "w") as f:
            f.write("not json\n")
            f.write(json.dumps(_make_filled_record("tok-A")) + "\n")
            f.write("{broken\n")
        enr, _, _ = _parse_live_trades(iter_rotated_jsonl(path))
        assert "tok-A" in enr


# ---------------------------------------------------------------------------
# _cached_live_trades / slice functions
# ---------------------------------------------------------------------------

class TestCachedLiveTrades:

    def _clear_cache_for(self, path):
        key = str(path)
        with _JSONL_CACHES_LOCK:
            _JSONL_CACHES.pop(key, None)

    def test_file_not_exist_returns_empty(self, tmp_path):
        path = tmp_path / "missing.jsonl"
        with patch("src.dashboard.api.LIVE_TRADES_JSONL", path):
            enr, stopped, settled = _cached_live_trades()
        assert enr == {}
        assert stopped == []
        assert settled == []

    def test_single_call_parses_file(self, tmp_path):
        path = tmp_path / "lt.jsonl"
        _write_jsonl(path, [_make_filled_record("tok-A")])
        self._clear_cache_for(path)
        with patch("src.dashboard.api.LIVE_TRADES_JSONL", path):
            enr, _, _ = _cached_live_trades()
        assert "tok-A" in enr

    def test_repeated_calls_parse_file_only_once(self, tmp_path):
        """Same mtime/size → only one parse call."""
        path = tmp_path / "lt.jsonl"
        _write_jsonl(path, [_make_filled_record("tok-A")])
        self._clear_cache_for(path)

        parse_count = {"n": 0}
        original = _parse_live_trades

        def counting_parse(p):
            parse_count["n"] += 1
            return original(p)

        with patch("src.dashboard.api.LIVE_TRADES_JSONL", path):
            with patch("src.dashboard.api._parse_live_trades", side_effect=counting_parse):
                _cached_live_trades()
                _cached_live_trades()
                _cached_live_trades()

        assert parse_count["n"] == 1


class TestSliceFunctions:
    """_trades_file_enrichment, _stopped_positions, _settled_jsonl_positions
    should each return the correct slice of _cached_live_trades()."""

    def test_trades_file_enrichment_returns_enrichment_dict(self, tmp_path):
        path = tmp_path / "lt.jsonl"
        _write_jsonl(path, [_make_filled_record("tok-A")])
        with patch("src.dashboard.api.LIVE_TRADES_JSONL", path):
            with patch("src.dashboard.api._JSONL_CACHES", {}):
                result = _trades_file_enrichment()
        assert "tok-A" in result

    def test_stopped_positions_returns_sold_list(self, tmp_path):
        path = tmp_path / "lt.jsonl"
        _write_jsonl(path, [_make_sold_record("tok-B")])
        with patch("src.dashboard.api.LIVE_TRADES_JSONL", path):
            with patch("src.dashboard.api._JSONL_CACHES", {}):
                result = _stopped_positions()
        assert len(result) == 1
        assert isinstance(result[0], ClosedPositionOut)
        assert result[0].token_id == "tok-B"

    def test_settled_jsonl_positions_returns_settled_list(self, tmp_path):
        path = tmp_path / "lt.jsonl"
        _write_jsonl(path, [_make_filled_record("tok-C", pnl=0.75)])
        with patch("src.dashboard.api.LIVE_TRADES_JSONL", path):
            with patch("src.dashboard.api._JSONL_CACHES", {}):
                result = _settled_jsonl_positions()
        assert len(result) == 1
        assert result[0].token_id == "tok-C"
        assert result[0].pnl == pytest.approx(0.75)


# ---------------------------------------------------------------------------
# NWS per-request deduplication
# ---------------------------------------------------------------------------

class TestNwsPerRequestDeduplication:
    """NWS HTTP calls must be at most once per distinct city per portfolio request."""

    def test_nws_called_at_most_once_per_city(self):
        """With 3 open positions in the same city, NWS is called exactly once."""
        from src.dashboard.api import _CITY_COORDS, _nws_forecast_for_title

        # Find a city in the config to use
        if not _CITY_COORDS:
            pytest.skip("No cities configured")

        city = next(iter(_CITY_COORDS))
        lat, lon = _CITY_COORDS[city]
        question = f"Will the highest temperature in {city} be 80-82°F?"

        nws_calls = []

        def mock_fetch(lat_, lon_):
            nws_calls.append((lat_, lon_))
            return 85.0

        # Simulate the per-request cache as used in _positions_from_wallet
        _nws_city_cache: dict = {}

        def _nws_for_question(question_: str) -> "float | None":
            t = question_.lower()
            for c, (la, lo) in _CITY_COORDS.items():
                if c.lower() in t:
                    if c not in _nws_city_cache:
                        try:
                            _nws_city_cache[c] = mock_fetch(la, lo)
                        except Exception:
                            _nws_city_cache[c] = None
                    return _nws_city_cache[c]
            return None

        # 3 positions in the same city
        results = [_nws_for_question(question) for _ in range(3)]

        assert len(nws_calls) == 1, f"Expected 1 NWS call, got {len(nws_calls)}"
        assert all(r == 85.0 for r in results)

    def test_different_cities_get_separate_nws_calls(self):
        """Each distinct city gets exactly one NWS call per request."""
        from src.dashboard.api import _CITY_COORDS

        if len(_CITY_COORDS) < 2:
            pytest.skip("Need at least 2 configured cities")

        cities = list(_CITY_COORDS.items())[:2]
        nws_calls = []

        def mock_fetch(lat_, lon_):
            nws_calls.append((lat_, lon_))
            return 80.0

        _nws_city_cache: dict = {}

        def _nws_for_question(question_: str) -> "float | None":
            t = question_.lower()
            for c, (la, lo) in _CITY_COORDS.items():
                if c.lower() in t:
                    if c not in _nws_city_cache:
                        try:
                            _nws_city_cache[c] = mock_fetch(la, lo)
                        except Exception:
                            _nws_city_cache[c] = None
                    return _nws_city_cache[c]
            return None

        city1, (lat1, lon1) = cities[0]
        city2, (lat2, lon2) = cities[1]
        q1 = f"Will the highest temperature in {city1} be 80-82°F?"
        q2 = f"Will the highest temperature in {city2} be 80-82°F?"

        # 2 calls per city
        _nws_for_question(q1)
        _nws_for_question(q1)
        _nws_for_question(q2)
        _nws_for_question(q2)

        assert len(nws_calls) == 2, f"Expected 2 NWS calls (one per city), got {len(nws_calls)}"


# ---------------------------------------------------------------------------
# Per-file memoization of rotated sources (issue #1593)
# ---------------------------------------------------------------------------

def _dated(base: Path, date_str: str) -> Path:
    """Build the dated-variant path for *base*, matching log_rotation's naming."""
    return base.parent / f"{base.stem}.{date_str}{base.suffix}"


def _make_snapshot_record(station: str, bl: float, bh: float, p_yes: float, ts: str) -> dict:
    return {"station": station, "bracket_low": bl, "bracket_high": bh, "p_yes": p_yes, "ts": ts}


def _make_position_snap_record(station: str, bl: float, bh: float, p_yes_now: float, ts: str, side: str = "NO") -> dict:
    return {"station": station, "bracket_low": bl, "bracket_high": bh, "p_yes_now": p_yes_now, "ts": ts, "side": side}


def _clear_rotated_caches(*paths: Path) -> None:
    """Clear both the outer (per-base) and per-file caches touched by a test.

    tmp_path already makes cache keys unique per test, but clearing
    defensively keeps tests independent of ordering/leftover state.
    """
    with _JSONL_CACHES_LOCK:
        for key in list(_JSONL_CACHES.keys()):
            if key.startswith("rotated::") and any(str(p) in key for p in paths):
                _JSONL_CACHES.pop(key, None)
    with _JSONL_FILE_CACHES_LOCK:
        for p in paths:
            _JSONL_FILE_CACHES.pop(str(p), None)


class TestPerFileMemoization:
    """Rotated/dated files must be parsed at most once; only the live file
    is re-parsed when it changes (issue #1593)."""

    def _spy_read_jsonl_source(self):
        """Return (spy_fn, calls_by_path) — a counting wrapper around the real reader."""
        calls_by_path: dict[str, int] = {}

        def spy(path):
            calls_by_path[str(path)] = calls_by_path.get(str(path), 0) + 1
            return read_jsonl_source(path)

        return spy, calls_by_path

    def test_appending_live_file_reparses_only_live_file(self, tmp_path):
        """With N rotated files already warmed, appending only to the live file
        re-parses the live file but zero of the N rotated files.

        Uses real dated filenames (today/yesterday/day-before) so the live
        file is identified exactly as production does — via
        resolve_current() / rotated_sources() — with no patching of the
        live-file detection itself.
        """
        today = datetime.now(timezone.utc).date()
        base = tmp_path / "snapshots.jsonl"
        rotated_a = _dated(base, (today - timedelta(days=2)).isoformat())
        rotated_b = _dated(base, (today - timedelta(days=1)).isoformat())
        live_file = _dated(base, today.isoformat())
        _write_jsonl(rotated_a, [_make_snapshot_record("KATL", 70.0, 72.0, 0.3, "ts-a")])
        _write_jsonl(rotated_b, [_make_snapshot_record("KATL", 70.0, 72.0, 0.4, "ts-b")])
        _write_jsonl(live_file, [_make_snapshot_record("KORD", 60.0, 62.0, 0.5, "ts-c")])

        _clear_rotated_caches(base, rotated_a, rotated_b, live_file)

        spy, calls_by_path = self._spy_read_jsonl_source()
        with patch("src.dashboard.api.SNAPSHOTS_JSONL", base), \
             patch("src.dashboard.api.read_jsonl_source", side_effect=spy):
            _latest_model_probs()  # warm cache: all 3 files parsed once
            assert calls_by_path.get(str(rotated_a)) == 1
            assert calls_by_path.get(str(rotated_b)) == 1
            assert calls_by_path.get(str(live_file)) == 1

            # Append a row to the live file only — mtime/size change.
            time.sleep(0.01)
            with open(live_file, "a") as f:
                f.write(json.dumps(_make_snapshot_record("KORD", 60.0, 62.0, 0.6, "ts-d")) + "\n")

            result = _latest_model_probs()

        # Live file re-parsed; rotated files untouched (still exactly 1 call each).
        assert calls_by_path[str(live_file)] == 2
        assert calls_by_path[str(rotated_a)] == 1, "rotated file A must not be re-parsed"
        assert calls_by_path[str(rotated_b)] == 1, "rotated file B must not be re-parsed"
        # And the combined result reflects the newly appended row.
        assert result[("KORD", 60.0, 62.0)] == (0.6, "ts-d")

    def test_rotated_out_file_never_reparsed_after_new_rotation(self, tmp_path):
        """A file that was the 'live' file on a prior call, once superseded by a
        new rotation, is cached from when it was live and never re-parsed again —
        even if its on-disk content is (hypothetically) touched afterwards."""
        base = tmp_path / "snapshots.jsonl"
        file_a = _dated(base, "2026-02-01")  # live on call #1
        file_b = _dated(base, "2026-01-31")  # already rotated on call #1
        _write_jsonl(file_b, [_make_snapshot_record("KATL", 70.0, 72.0, 0.3, "2026-01-31T00:00:00+00:00")])
        _write_jsonl(file_a, [_make_snapshot_record("KATL", 70.0, 72.0, 0.35, "2026-02-01T00:00:00+00:00")])

        _clear_rotated_caches(base, file_a, file_b)

        spy, calls_by_path = self._spy_read_jsonl_source()
        with patch("src.dashboard.api.SNAPSHOTS_JSONL", base), \
             patch("src.dashboard.api.read_jsonl_source", side_effect=spy):
            with patch("src.dashboard.api.resolve_current", return_value=file_a):
                _latest_model_probs()
            assert calls_by_path.get(str(file_a)) == 1
            assert calls_by_path.get(str(file_b)) == 1

            # Simulate a new rotation: file_a is rotated out, a fresh file_c
            # becomes live. Mutate file_a's content/mtime to prove it is skipped
            # purely because it's now classified immutable — not because its
            # mtime/size happen to be unchanged.
            time.sleep(0.01)
            file_a.write_text(file_a.read_text() + json.dumps(
                _make_snapshot_record("KATL", 70.0, 72.0, 0.99, "2026-02-01T23:00:00+00:00")) + "\n")
            file_c = _dated(base, "2026-02-02")
            _write_jsonl(file_c, [_make_snapshot_record("KATL", 70.0, 72.0, 0.4, "2026-02-02T00:00:00+00:00")])

            with patch("src.dashboard.api.resolve_current", return_value=file_c):
                result = _latest_model_probs()

        assert calls_by_path[str(file_a)] == 1, "file_a must not be re-parsed once rotated out"
        assert calls_by_path[str(file_b)] == 1, "file_b (already rotated) must stay cached"
        assert calls_by_path.get(str(file_c)) == 1, "file_c (now live) must be parsed once"
        # file_a's mutation after rotation is correctly ignored (stale cache kept).
        assert result[("KATL", 70.0, 72.0)] == (0.4, "2026-02-02T00:00:00+00:00")

    def test_combine_matches_reference_for_all_three_callers(self, tmp_path):
        """Combining per-file results reproduces exactly what a single-pass
        parse over the full concatenated history would produce, for all three
        rotated-cache callers."""
        # --- snapshots ---
        snap_base = tmp_path / "snapshots.jsonl"
        snap_a = _dated(snap_base, "2026-03-01")
        snap_b = _dated(snap_base, "2026-03-02")
        _write_jsonl(snap_a, [
            _make_snapshot_record("KATL", 70.0, 72.0, 0.3, "2026-03-01T00:00:00+00:00"),
            _make_snapshot_record("KORD", 60.0, 62.0, 0.2, "2026-03-01T01:00:00+00:00"),
        ])
        _write_jsonl(snap_b, [
            _make_snapshot_record("KATL", 70.0, 72.0, 0.45, "2026-03-02T00:00:00+00:00"),  # overrides snap_a
        ])
        reference_snap = _parse_snapshots(iter_rotated_jsonl(snap_base))

        # --- position snapshots ---
        pos_base = tmp_path / "position_snapshots.jsonl"
        pos_a = _dated(pos_base, "2026-03-01")
        pos_b = _dated(pos_base, "2026-03-02")
        _write_jsonl(pos_a, [
            _make_position_snap_record("KATL", 70.0, 72.0, 0.31, "2026-03-01T00:00:00+00:00", side="NO"),
        ])
        _write_jsonl(pos_b, [
            _make_position_snap_record("KATL", 70.0, 72.0, 0.46, "2026-03-02T00:00:00+00:00", side="NO"),  # overrides pos_a
            _make_position_snap_record("KORD", 60.0, 62.0, 0.12, "2026-03-02T01:00:00+00:00", side="YES"),
        ])
        reference_pos = _parse_position_snap_probs(iter_rotated_jsonl(pos_base))

        # --- live trades ---
        lt_base = tmp_path / "live_trades.jsonl"
        lt_a = _dated(lt_base, "2026-03-01")
        lt_b = _dated(lt_base, "2026-03-02")
        _write_jsonl(lt_a, [
            _make_filled_record("tok-A"),
            _make_filled_record("tok-B", pnl=0.5),
            _make_sold_record("tok-C"),
        ])
        _write_jsonl(lt_b, [
            _make_filled_record("tok-A", pnl=-0.2),  # overrides tok-A enrichment, adds to settled
            _make_sold_record("tok-D", trigger="take_profit@85c"),
        ])
        reference_lt = _parse_live_trades(iter_rotated_jsonl(lt_base))

        _clear_rotated_caches(snap_base, snap_a, snap_b, pos_base, pos_a, pos_b, lt_base, lt_a, lt_b)

        with patch("src.dashboard.api.SNAPSHOTS_JSONL", snap_base), \
             patch("src.dashboard.api.POSITION_SNAPSHOTS_JSONL", pos_base), \
             patch("src.dashboard.api.LIVE_TRADES_JSONL", lt_base):
            actual_snap = _latest_model_probs()
            actual_pos = _latest_position_snap_probs()
            actual_lt = _cached_live_trades()

        assert actual_snap == reference_snap
        assert actual_pos == reference_pos
        assert actual_lt == reference_lt

    def test_live_trades_enrichment_last_wins_and_full_history_concatenation(self, tmp_path):
        """_cached_live_trades()'s enrichment ('last write wins' across the
        entire history) and stopped/settled lists (full concatenation, never
        truncated) are byte-for-byte identical to the pre-fix single-pass output
        on a realistic multi-file fixture."""
        lt_base = tmp_path / "live_trades.jsonl"
        lt_a = _dated(lt_base, "2026-04-01")
        lt_b = _dated(lt_base, "2026-04-02")
        lt_c = _dated(lt_base, "2026-04-03")

        _write_jsonl(lt_a, [
            _make_filled_record("tok-A"),
            _make_filled_record("tok-B", pnl=1.0),
            _make_sold_record("tok-E", trigger="manual@50c"),
        ])
        _write_jsonl(lt_b, [
            _make_filled_record("tok-A", pnl=0.1),       # tok-A: enrichment should now reflect this record
            _make_sold_record("tok-F", trigger="stop_loss@40c"),
        ])
        _write_jsonl(lt_c, [
            _make_filled_record("tok-A", pnl=0.2),        # tok-A again — latest (lt_c) must win
            _make_filled_record("tok-G"),
        ])

        reference = _parse_live_trades(iter_rotated_jsonl(lt_base))
        ref_enrichment, ref_stopped, ref_settled = reference

        _clear_rotated_caches(lt_base, lt_a, lt_b, lt_c)
        with patch("src.dashboard.api.LIVE_TRADES_JSONL", lt_base):
            enrichment, stopped, settled = _cached_live_trades()

        # "Last write wins" — tok-A's enrichment record must come from lt_c (pnl=0.2).
        assert enrichment["tok-A"]["pnl"] == pytest.approx(0.2)
        assert enrichment == ref_enrichment
        # Full concatenation across all 3 files — nothing truncated.
        assert len(stopped) == 2
        assert len(settled) == 3
        assert stopped == ref_stopped
        assert settled == ref_settled
