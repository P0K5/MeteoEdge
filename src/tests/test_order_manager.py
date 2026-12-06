"""Unit tests for src/execution/order_manager.py.

Covers:
- OrderManager.reconcile_timeout_fills(): patches timeout->filled for held tokens,
  leaves non-held records alone, skips missing file / empty wallet.
  Rotation-aware: iterates all rotated JSONL sources, skips .gz archives.
  DB sync: updates trades.outcome, inserts row if absent.
- OrderManager.check_take_profit_exits(): sells when best_bid >= target, skips
  when below target, handles 404 resolved markets, handles balance=0 error.
- OrderManager.sync_open_orders(): open exchange orders are added to dedup guard;
  filled positions from DB or JSONL are added; expired / missing records are removed.
"""
import gzip as _gzip
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Stub out py_clob_client_v2 before any project imports.
# ---------------------------------------------------------------------------
_clob_stub = ModuleType("py_clob_client_v2")
_clob_stub.ClobClient = MagicMock  # type: ignore[attr-defined]
_clob_types_stub = ModuleType("py_clob_client_v2.clob_types")
for _name in (
    "AssetType",
    "BalanceAllowanceParams",
    "CreateOrderOptions",
    "OrderArgs",
    "OpenOrderParams",
    "OrderPayload",
    "OrderType",
    "TradeParams",
):
    setattr(_clob_types_stub, _name, MagicMock)
sys.modules.setdefault("py_clob_client_v2", _clob_stub)
sys.modules.setdefault("py_clob_client_v2.clob_types", _clob_types_stub)

from src.execution.order_manager import OrderManager  # noqa: E402
import src.data.polymarket  # noqa: E402  -- pre-load so patch("src.data.polymarket.get_orderbook") is reliable
import src.scripts.run  # noqa: E402  -- pre-load so patch("src.scripts.run.*") is reliable


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_om() -> OrderManager:
    return OrderManager()


def _write_jsonl(path: Path, records: list) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in records))


def _live_trader(fill_size: float = 1.0):
    """A live_trader stub whose get_order_fill_size confirms every order_id
    filled *fill_size* shares -- used where a test just needs 'reconcile
    treats this timeout record as a genuine fill' (issue #993 gates the
    outcome patch on this authority, same as #977/#983 gate open_positions)."""
    lt = MagicMock()
    lt.get_order_fill_size.return_value = fill_size
    return lt


# ===========================================================================
# _fetch_wallet_positions_raw -- caching (issue #1523, #1532)
# ===========================================================================

class TestFetchWalletPositionsRawCache:
    """_fetch_wallet_positions_raw caches both successes and failures."""

    def test_caches_failure_so_same_poll_caller_does_not_duplicate_429(self):
        """When a 429 failure occurs, second same-poll caller gets cached exception
        without making its own fetch-then-retry sequence.

        This test verifies the fix for issue #1532: mock httpx.get to always
        return 429, call _fetch_wallet_positions_raw twice in quick succession
        (simulating two callers in one poll), and verify the mock is hit only
        twice (initial + retry) instead of four times (2 callers × 2 calls).
        """
        from src.execution.order_manager import (
            _fetch_wallet_positions_raw,
            _wallet_positions_cache,
            _wallet_positions_cache_lock,
        )

        # Clear the cache before the test
        with _wallet_positions_cache_lock:
            _wallet_positions_cache.clear()

        mock_response = MagicMock()
        mock_response.status_code = 429
        mock_response.headers = {}

        with patch("httpx.get", return_value=mock_response) as mock_get:
            wallet = "0xtest_wallet_1532"

            # First call: should make 2 HTTP calls (initial + retry)
            with pytest.raises(Exception):  # Will raise HTTPStatusError from raise_for_status
                _fetch_wallet_positions_raw(wallet)

            assert mock_get.call_count == 2, \
                f"First call should make 2 HTTP calls (initial + retry), got {mock_get.call_count}"

            # Second call (same-poll): should NOT make any new HTTP calls,
            # should get the cached exception and re-raise it immediately
            with pytest.raises(Exception):
                _fetch_wallet_positions_raw(wallet)

            assert mock_get.call_count == 2, \
                f"Second call should use cached exception, not make new calls; total calls should stay 2, got {mock_get.call_count}"


# ===========================================================================
# reconcile_timeout_fills
# ===========================================================================

class TestReconcileTimeoutFills:
    """reconcile_timeout_fills rewrites 'timeout' -> 'filled' when the token is held."""

    def test_noop_when_file_missing(self, tmp_path):
        """No file — returns silently without raising."""
        om = _make_om()
        missing = tmp_path / "live_trades.jsonl"
        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", missing), \
             patch("src.execution.order_manager._wallet_held_token_ids") as mock_wallet:
            om.reconcile_timeout_fills("ts-1")
        mock_wallet.assert_not_called()

    def test_noop_when_wallet_empty(self, tmp_path):
        """Wallet returns no tokens — file is left unchanged."""
        om = _make_om()
        f = tmp_path / "live_trades.jsonl"
        record = {"asset_id": "tok-A", "outcome": "timeout"}
        _write_jsonl(f, [record])
        original = f.read_text()

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f), \
             patch("src.execution.order_manager._wallet_held_token_ids", return_value=set()):
            om.reconcile_timeout_fills("ts-1")

        assert f.read_text() == original

    def test_patches_timeout_record_when_token_held(self, tmp_path):
        """timeout record for a held token is rewritten to filled."""
        om = _make_om()
        f = tmp_path / "live_trades.jsonl"
        record = {"asset_id": "tok-B", "outcome": "timeout", "station": "KORD", "order_id": "ord-B"}
        _write_jsonl(f, [record])

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f), \
             patch("src.execution.order_manager._wallet_held_token_ids", return_value={"tok-B"}):
            om.reconcile_timeout_fills("ts-2026", live_trader=_live_trader())

        patched = [json.loads(ln) for ln in f.read_text().splitlines() if ln.strip()]
        assert len(patched) == 1
        assert patched[0]["outcome"] == "filled"
        assert patched[0]["reconciled_at"] == "ts-2026"
        assert patched[0]["station"] == "KORD"

    def test_non_held_timeout_record_not_patched(self, tmp_path):
        """timeout record for token NOT in wallet is left alone."""
        om = _make_om()
        f = tmp_path / "live_trades.jsonl"
        record = {"asset_id": "tok-C", "outcome": "timeout"}
        _write_jsonl(f, [record])

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f), \
             patch("src.execution.order_manager._wallet_held_token_ids", return_value={"tok-other"}):
            om.reconcile_timeout_fills("ts-3")

        lines = [json.loads(ln) for ln in f.read_text().splitlines() if ln.strip()]
        assert lines[0]["outcome"] == "timeout"
        assert "reconciled_at" not in lines[0]

    def test_filled_outcome_for_held_token_not_overwritten(self, tmp_path):
        """'filled' outcome for a held token is NOT overwritten."""
        om = _make_om()
        f = tmp_path / "live_trades.jsonl"
        records = [
            {"asset_id": "tok-D", "outcome": "filled", "order_id": "ord-D1"},
            {"asset_id": "tok-D", "outcome": "timeout", "order_id": "ord-D2"},
        ]
        _write_jsonl(f, records)

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f), \
             patch("src.execution.order_manager._wallet_held_token_ids", return_value={"tok-D"}):
            om.reconcile_timeout_fills("ts-4", live_trader=_live_trader())

        lines = [json.loads(ln) for ln in f.read_text().splitlines() if ln.strip()]
        assert lines[0]["outcome"] == "filled"
        assert "reconciled_at" not in lines[0]
        assert lines[1]["outcome"] == "filled"
        assert lines[1]["reconciled_at"] == "ts-4"

    def test_uses_no_token_id_field_as_fallback(self, tmp_path):
        """Falls back to 'no_token_id' field when 'asset_id' is absent."""
        om = _make_om()
        f = tmp_path / "live_trades.jsonl"
        record = {"no_token_id": "tok-E", "outcome": "timeout", "order_id": "ord-E"}
        _write_jsonl(f, [record])

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f), \
             patch("src.execution.order_manager._wallet_held_token_ids", return_value={"tok-E"}):
            om.reconcile_timeout_fills("ts-5", live_trader=_live_trader())

        lines = [json.loads(ln) for ln in f.read_text().splitlines() if ln.strip()]
        assert lines[0]["outcome"] == "filled"

    def test_multiple_held_tokens_all_patched(self, tmp_path):
        """All timeout records for held tokens are patched in one pass."""
        om = _make_om()
        f = tmp_path / "live_trades.jsonl"
        records = [
            {"asset_id": "tok-F", "outcome": "timeout", "order_id": "ord-F"},
            {"asset_id": "tok-G", "outcome": "timeout", "order_id": "ord-G"},
            {"asset_id": "tok-H", "outcome": "timeout", "order_id": "ord-H"},
        ]
        _write_jsonl(f, records)

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f), \
             patch("src.execution.order_manager._wallet_held_token_ids", return_value={"tok-F", "tok-H"}):
            om.reconcile_timeout_fills("ts-6", live_trader=_live_trader())

        lines = [json.loads(ln) for ln in f.read_text().splitlines() if ln.strip()]
        outcomes = {ln["asset_id"]: ln["outcome"] for ln in lines}
        assert outcomes["tok-F"] == "filled"
        assert outcomes["tok-G"] == "timeout"  # not held
        assert outcomes["tok-H"] == "filled"

    def test_malformed_json_line_preserved(self, tmp_path):
        """Malformed JSON lines are passed through unchanged."""
        om = _make_om()
        f = tmp_path / "live_trades.jsonl"
        f.write_text('NOT_JSON\n{"asset_id": "tok-J", "outcome": "timeout", "order_id": "ord-J"}\n')

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f), \
             patch("src.execution.order_manager._wallet_held_token_ids", return_value={"tok-J"}):
            om.reconcile_timeout_fills("ts-8", live_trader=_live_trader())

        lines = f.read_text().splitlines()
        assert lines[0] == "NOT_JSON"
        assert json.loads(lines[1])["outcome"] == "filled"

    def test_blank_lines_preserved(self, tmp_path):
        """Blank lines in the JSONL are preserved as-is (not counted as patches)."""
        om = _make_om()
        f = tmp_path / "live_trades.jsonl"
        f.write_text('{"asset_id": "tok-I", "outcome": "timeout", "order_id": "ord-I"}\n\n')

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f), \
             patch("src.execution.order_manager._wallet_held_token_ids", return_value={"tok-I"}):
            om.reconcile_timeout_fills("ts-7", live_trader=_live_trader())

        content = f.read_text()
        non_blank = [ln for ln in content.splitlines() if ln.strip()]
        assert len(non_blank) == 1
        assert json.loads(non_blank[0])["outcome"] == "filled"


# ===========================================================================
# reconcile_timeout_fills — rotation-aware and DB sync
# ===========================================================================

class TestReconcileRotationAware:
    """reconcile_timeout_fills must iterate all rotated JSONL sources correctly."""

    def test_only_dated_token_patched_when_plain_file_has_different_token(self, tmp_path):
        """Plain file has token-A (not in wallet); dated file has token-B (in wallet).
        Only the dated file record must be patched."""
        om = _make_om()
        base = tmp_path / "live_trades.jsonl"
        dated = tmp_path / "live_trades.2026-06-20.jsonl"

        # Plain file: token-A (not in wallet)
        _write_jsonl(base, [{"asset_id": "tok-A", "outcome": "timeout", "order_id": "ord-A"}])
        # Dated file: token-B (in wallet)
        _write_jsonl(dated, [{"asset_id": "tok-B", "outcome": "timeout", "order_id": "ord-B2"}])

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", base), \
             patch("src.execution.order_manager._wallet_held_token_ids",
                   return_value={"tok-B"}):
            om.reconcile_timeout_fills("ts-rot-1", live_trader=_live_trader())

        plain_lines = [json.loads(ln) for ln in base.read_text().splitlines() if ln.strip()]
        dated_lines = [json.loads(ln) for ln in dated.read_text().splitlines() if ln.strip()]

        assert plain_lines[0]["outcome"] == "timeout"   # not patched
        assert dated_lines[0]["outcome"] == "filled"    # patched
        assert dated_lines[0]["reconciled_at"] == "ts-rot-1"

    def test_gz_file_not_rewritten(self, tmp_path):
        """Records in .gz archives are visible for reads but the archive is never rewritten."""
        om = _make_om()
        base = tmp_path / "live_trades.jsonl"
        gz_path = tmp_path / "live_trades.2026-06-19.jsonl.gz"

        record = {"asset_id": "tok-gz", "outcome": "timeout"}
        with _gzip.open(gz_path, "wt", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")

        gz_mtime_before = gz_path.stat().st_mtime

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", base), \
             patch("src.execution.order_manager._wallet_held_token_ids",
                   return_value={"tok-gz"}):
            om.reconcile_timeout_fills("ts-rot-2")

        # .gz file must not have been modified
        assert gz_path.stat().st_mtime == gz_mtime_before
        # Content unchanged
        with _gzip.open(gz_path, "rt", encoding="utf-8") as fh:
            content2 = [json.loads(ln) for ln in fh if ln.strip()]
        assert content2[0]["outcome"] == "timeout"

    def test_multiple_dated_files_all_patched(self, tmp_path):
        """All dated JSONL files with matching tokens are patched in one reconcile pass."""
        om = _make_om()
        base = tmp_path / "live_trades.jsonl"
        dated1 = tmp_path / "live_trades.2026-06-18.jsonl"
        dated2 = tmp_path / "live_trades.2026-06-19.jsonl"
        dated3 = tmp_path / "live_trades.2026-06-20.jsonl"

        _write_jsonl(dated1, [{"asset_id": "tok-d1", "outcome": "timeout", "order_id": "ord-d1"}])
        _write_jsonl(dated2, [{"asset_id": "tok-d2", "outcome": "timeout", "order_id": "ord-d2"}])
        _write_jsonl(dated3, [{"asset_id": "tok-d3", "outcome": "timeout", "order_id": "ord-d3"}])

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", base), \
             patch("src.execution.order_manager._wallet_held_token_ids",
                   return_value={"tok-d1", "tok-d3"}):
            om.reconcile_timeout_fills("ts-rot-3", live_trader=_live_trader())

        d1 = [json.loads(ln) for ln in dated1.read_text().splitlines() if ln.strip()]
        d2 = [json.loads(ln) for ln in dated2.read_text().splitlines() if ln.strip()]
        d3 = [json.loads(ln) for ln in dated3.read_text().splitlines() if ln.strip()]

        assert d1[0]["outcome"] == "filled"
        assert d2[0]["outcome"] == "timeout"   # not in wallet
        assert d3[0]["outcome"] == "filled"

    def test_noop_when_no_sources_at_all(self, tmp_path):
        """No plain file, no dated files -> _wallet_held_token_ids never called."""
        om = _make_om()
        base = tmp_path / "live_trades.jsonl"  # does not exist

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", base), \
             patch("src.execution.order_manager._wallet_held_token_ids") as mock_w:
            om.reconcile_timeout_fills("ts-rot-4")

        mock_w.assert_not_called()

    def test_idempotent_second_run_produces_no_patches(self, tmp_path):
        """Running reconcile twice produces zero new patches on the second pass."""
        om = _make_om()
        base = tmp_path / "live_trades.jsonl"
        dated = tmp_path / "live_trades.2026-06-20.jsonl"
        _write_jsonl(dated, [{"asset_id": "tok-idem", "outcome": "timeout", "order_id": "ord-idem"}])

        wallet = {"tok-idem"}
        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", base), \
             patch("src.execution.order_manager._wallet_held_token_ids",
                   return_value=wallet):
            om.reconcile_timeout_fills("ts-idem-1", live_trader=_live_trader())

        # First run patched it. Now run again.
        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", base), \
             patch("src.execution.order_manager._wallet_held_token_ids",
                   return_value=wallet):
            om.reconcile_timeout_fills("ts-idem-2", live_trader=_live_trader())

        lines = [json.loads(ln) for ln in dated.read_text().splitlines() if ln.strip()]
        assert lines[0]["outcome"] == "filled"
        assert lines[0]["reconciled_at"] == "ts-idem-1"  # unchanged on second pass


class TestReconcileDbSync:
    """reconcile_timeout_fills must keep the DB trades table in sync."""

    def _make_db(self):
        from src.data.db import Database
        return Database(":memory:")

    def _insert_trade(self, db, order_id="ord-001", outcome="timeout"):
        return db.insert_trade(
            ts="2026-06-20T10:00:00Z", station="KORD",
            ticker="KORD-80-82", bracket_low=80.0, bracket_high=82.0,
            side="NO", predicted_price=72, actual_price=72,
            predicted_edge=0.05, mode="live", capital_before=1000.0,
            order_id=order_id, outcome=outcome,
        )

    def test_db_row_outcome_updated_to_filled(self, tmp_path):
        """After reconcile, existing DB trades row has outcome='filled'."""
        om = _make_om()
        db = self._make_db()
        self._insert_trade(db, order_id="ord-db-1", outcome="timeout")

        base = tmp_path / "live_trades.jsonl"
        dated = tmp_path / "live_trades.2026-06-20.jsonl"
        _write_jsonl(dated, [{"asset_id": "tok-db-1", "outcome": "timeout",
                               "order_id": "ord-db-1", "price_cents": 72}])

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", base), \
             patch("src.execution.order_manager._wallet_held_token_ids",
                   return_value={"tok-db-1"}):
            om.reconcile_timeout_fills("ts-db-1", db=db, live_trader=_live_trader())

        cur = db._conn.execute("SELECT outcome FROM trades WHERE order_id=?", ("ord-db-1",))
        row = cur.fetchone()
        assert row is not None
        assert row[0] == "filled"

    def test_db_row_inserted_when_absent(self, tmp_path):
        """When no DB row exists for the order_id, one is inserted with outcome='filled'."""
        om = _make_om()
        db = self._make_db()

        base = tmp_path / "live_trades.jsonl"
        dated = tmp_path / "live_trades.2026-06-20.jsonl"
        record = {
            "asset_id": "tok-new", "outcome": "timeout",
            "order_id": "ord-new-1", "price_cents": 68,
            "ts": "2026-06-20T10:00:00Z", "station": "KORD",
            "ticker": "KORD-80-82", "bracket_low": 80.0, "bracket_high": 82.0,
            "side": "NO", "predicted_price": 68, "edge_cents": 0.05,
            "size_eur": 5.0,
        }
        _write_jsonl(dated, [record])

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", base), \
             patch("src.execution.order_manager._wallet_held_token_ids",
                   return_value={"tok-new"}):
            om.reconcile_timeout_fills("ts-db-2", db=db, live_trader=_live_trader())

        cur = db._conn.execute(
            "SELECT outcome, order_id FROM trades WHERE order_id=?", ("ord-new-1",)
        )
        row = cur.fetchone()
        assert row is not None, "Trade row should have been inserted"
        assert row[0] == "filled"

    def test_no_db_writes_on_second_run(self, tmp_path):
        """Idempotent: second reconcile triggers 0 new DB writes (outcome already filled)."""
        om = _make_om()
        db = self._make_db()
        self._insert_trade(db, order_id="ord-idem-db", outcome="timeout")

        base = tmp_path / "live_trades.jsonl"
        dated = tmp_path / "live_trades.2026-06-20.jsonl"
        _write_jsonl(dated, [{"asset_id": "tok-idem-db", "outcome": "timeout",
                               "order_id": "ord-idem-db", "price_cents": 72}])

        wallet = {"tok-idem-db"}
        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", base), \
             patch("src.execution.order_manager._wallet_held_token_ids",
                   return_value=wallet):
            om.reconcile_timeout_fills("ts-idem-db-1", db=db, live_trader=_live_trader())

        # Second run: JSONL now has outcome='filled', so no patch loop runs -> no DB write.
        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", base), \
             patch("src.execution.order_manager._wallet_held_token_ids",
                   return_value=wallet):
            om.reconcile_timeout_fills("ts-idem-db-2", db=db, live_trader=_live_trader())

        cur = db._conn.execute("SELECT outcome FROM trades WHERE order_id=?", ("ord-idem-db",))
        assert cur.fetchone()[0] == "filled"

    def test_no_db_call_when_db_is_none(self, tmp_path):
        """Passing db=None must not raise -- JSONL is still patched."""
        om = _make_om()
        base = tmp_path / "live_trades.jsonl"
        dated = tmp_path / "live_trades.2026-06-20.jsonl"
        _write_jsonl(dated, [{"asset_id": "tok-nodb", "outcome": "timeout",
                               "order_id": "ord-nodb"}])

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", base), \
             patch("src.execution.order_manager._wallet_held_token_ids",
                   return_value={"tok-nodb"}):
            om.reconcile_timeout_fills("ts-nodb", db=None, live_trader=_live_trader())

        lines = [json.loads(ln) for ln in dated.read_text().splitlines() if ln.strip()]
        assert lines[0]["outcome"] == "filled"


# ===========================================================================
# sync_open_orders
# ===========================================================================

class TestSyncOpenOrders:
    """sync_open_orders builds the dedup guard from exchange orders + filled positions."""

    def test_open_exchange_orders_added_to_guard(self):
        """Exchange open orders are added to _open_orders."""
        om = _make_om()
        trader = MagicMock()
        trader.client.get_open_orders.return_value = [
            {"asset_id": "tok-open-1"},
            {"asset_id": "tok-open-2"},
        ]
        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", Path("/nonexistent/path.jsonl")):
            om.sync_open_orders(trader)

        assert "tok-open-1" in om._open_orders
        assert "tok-open-2" in om._open_orders

    def test_db_positions_added_when_db_provided(self):
        """Filled positions from DB are added to the dedup guard."""
        om = _make_om()
        trader = MagicMock()
        trader.client.get_open_orders.return_value = []
        db = MagicMock()
        db.get_open_positions.return_value = [
            {"no_token_id": "tok-db-1"},
            {"no_token_id": "tok-db-2"},
        ]
        om.sync_open_orders(trader, db=db)

        assert "tok-db-1" in om._open_orders
        assert "tok-db-2" in om._open_orders
        db.get_open_positions.assert_called_once()

    def test_jsonl_positions_used_when_no_db(self, tmp_path):
        """Today's filled positions from JSONL are added when no DB is provided."""
        today = datetime.now(timezone.utc).date().isoformat()
        om = _make_om()
        trader = MagicMock()
        trader.client.get_open_orders.return_value = []

        f = tmp_path / "live_trades.jsonl"
        records = [
            {"no_token_id": "tok-jsonl-1", "end_date": today, "outcome": "filled"},
            {"no_token_id": "tok-jsonl-2", "end_date": today, "outcome": "filled"},
        ]
        _write_jsonl(f, records)

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f):
            om.sync_open_orders(trader)

        assert "tok-jsonl-1" in om._open_orders
        assert "tok-jsonl-2" in om._open_orders

    def test_only_today_positions_from_jsonl(self, tmp_path):
        """JSONL positions from other dates are not added to the guard."""
        today = datetime.now(timezone.utc).date().isoformat()
        yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()

        om = _make_om()
        trader = MagicMock()
        trader.client.get_open_orders.return_value = []

        f = tmp_path / "live_trades.jsonl"
        records = [
            {"no_token_id": "tok-today", "end_date": today, "outcome": "filled"},
            {"no_token_id": "tok-yesterday", "end_date": yesterday, "outcome": "filled"},
        ]
        _write_jsonl(f, records)

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f):
            om.sync_open_orders(trader)

        assert "tok-today" in om._open_orders
        assert "tok-yesterday" not in om._open_orders

    def test_non_filled_jsonl_records_excluded(self, tmp_path):
        """Only outcome='filled' records are added from JSONL — timeout/sold excluded."""
        today = datetime.now(timezone.utc).date().isoformat()
        om = _make_om()
        trader = MagicMock()
        trader.client.get_open_orders.return_value = []

        f = tmp_path / "live_trades.jsonl"
        records = [
            {"no_token_id": "tok-filled", "end_date": today, "outcome": "filled"},
            {"no_token_id": "tok-timeout", "end_date": today, "outcome": "timeout"},
            {"no_token_id": "tok-sold", "end_date": today, "outcome": "sold"},
        ]
        _write_jsonl(f, records)

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f):
            om.sync_open_orders(trader)

        assert "tok-filled" in om._open_orders
        assert "tok-timeout" not in om._open_orders
        assert "tok-sold" not in om._open_orders

    def test_open_orders_cleared_on_each_call(self):
        """_open_orders is reset on each sync call — stale entries do not persist."""
        om = _make_om()
        trader = MagicMock()
        trader.client.get_open_orders.return_value = [{"asset_id": "tok-stale"}]

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", Path("/nonexistent.jsonl")):
            om.sync_open_orders(trader)

        assert "tok-stale" in om._open_orders

        # Second call with empty exchange response — stale token should be gone
        trader.client.get_open_orders.return_value = []
        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", Path("/nonexistent.jsonl")):
            om.sync_open_orders(trader)

        assert "tok-stale" not in om._open_orders

    def test_exchange_error_falls_through_to_jsonl(self, tmp_path):
        """Exchange API failure is logged and sync continues with JSONL fallback."""
        today = datetime.now(timezone.utc).date().isoformat()
        om = _make_om()
        trader = MagicMock()
        trader.client.get_open_orders.side_effect = Exception("network error")

        f = tmp_path / "live_trades.jsonl"
        _write_jsonl(f, [{"no_token_id": "tok-fallback", "end_date": today, "outcome": "filled"}])

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f):
            om.sync_open_orders(trader)

        # JSONL fallback still works
        assert "tok-fallback" in om._open_orders

    def test_db_error_is_handled_gracefully(self):
        """DB read failure is caught; dedup guard still has exchange orders."""
        om = _make_om()
        trader = MagicMock()
        trader.client.get_open_orders.return_value = [{"asset_id": "tok-exchange"}]
        db = MagicMock()
        db.get_open_positions.side_effect = Exception("db error")

        om.sync_open_orders(trader, db=db)

        assert "tok-exchange" in om._open_orders

    def test_jsonl_position_without_no_token_id_skipped(self, tmp_path):
        """Records missing the no_token_id field are not added to the guard."""
        today = datetime.now(timezone.utc).date().isoformat()
        om = _make_om()
        trader = MagicMock()
        trader.client.get_open_orders.return_value = []

        f = tmp_path / "live_trades.jsonl"
        _write_jsonl(f, [{"end_date": today, "outcome": "filled"}])  # no no_token_id

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f):
            om.sync_open_orders(trader)

        assert len(om._open_orders) == 0

    def test_db_positions_without_no_token_id_skipped(self):
        """DB positions missing no_token_id key are not added to the guard."""
        om = _make_om()
        trader = MagicMock()
        trader.client.get_open_orders.return_value = []
        db = MagicMock()
        db.get_open_positions.return_value = [{"station": "KORD"}]  # no no_token_id

        om.sync_open_orders(trader, db=db)

        assert len(om._open_orders) == 0


# ===========================================================================
# check_take_profit_exits
# ===========================================================================

def _make_fill(
    token_id: str,
    predicted_price: int = 95,
    price_cents: int = 80,
    size_eur: float = 5.0,
) -> dict:
    return {
        "no_token_id": token_id,
        "predicted_price": predicted_price,
        "price_cents": price_cents,
        "size_eur": size_eur,
        "station": "KORD",
        "bracket_low": 80.0,
        "bracket_high": 82.0,
        "question": "Will Chicago reach 80-82F?",
        "ticker": "KORD-test",
    }


class TestCheckTakeProfitExits:
    """check_take_profit_exits sells when best_bid >= target, skips otherwise."""

    @pytest.fixture(autouse=True)
    def _reset_om(self):
        """Fresh OrderManager per test (avoids _sold_positions leaking)."""
        self.om = _make_om()

    def _make_trader(self, sell_result=("sell-id-1", 93)):
        trader = MagicMock()
        trader.sell_position.return_value = sell_result
        return trader

    def test_sells_when_bid_reaches_target(self):
        """best_bid >= predicted_price - buffer → sell is placed and position recorded."""
        token = "tok-tp-1"
        fill = _make_fill(token, predicted_price=95)
        fill["side"] = "NO"  # required for DB-based position lookup
        # target = 95 - 2 = 93; bid 95 > 93 → should sell (bid clearly above target)
        trader = self._make_trader(sell_result=("sell-tp-1", 95))
        mock_db = MagicMock()
        mock_db.get_open_positions.return_value = [fill]
        mock_db.close_positions_by_token.return_value = 1

        # Use patch with the module path to avoid lazy-import name-binding issues.
        # _record_sell_in_db lives in order_manager; _append_live_trade is in run.
        with patch("src.data.polymarket.get_orderbook",
                   return_value={"bids": [{"price": "0.95"}]}), \
             patch("src.execution.order_manager._record_sell_in_db"), \
             patch.object(src.scripts.run, "_append_live_trade"):
            self.om.check_take_profit_exits(trader, "ts-tp", db=mock_db)

        trader.sell_position.assert_called_once()
        assert trader.sell_position.call_args[0][0] == token
        assert token in self.om._sold_positions
        mock_db.close_positions_by_token.assert_called_with(token)

    def test_no_sell_when_bid_below_target(self):
        """best_bid < target → position is not touched."""
        token = "tok-tp-2"
        fill = _make_fill(token, predicted_price=95)
        # target = 93; bid 90 → no sell
        trader = self._make_trader()

        with patch("src.data.polymarket.get_orderbook",
                   return_value={"bids": [{"price": "0.90"}]}), \
             patch("src.execution.order_manager._load_open_no_positions", return_value=[fill]):
            self.om.check_take_profit_exits(trader, "ts-tp", db=None)

        trader.sell_position.assert_not_called()
        assert token not in self.om._sold_positions

    def test_already_sold_token_is_skipped(self):
        """Tokens in _sold_positions are skipped without fetching the orderbook."""
        token = "tok-tp-3"
        fill = _make_fill(token)
        self.om._sold_positions.add(token)
        trader = self._make_trader()

        with patch("src.data.polymarket.get_orderbook") as mock_ob, \
             patch("src.execution.order_manager._load_open_no_positions", return_value=[fill]):
            self.om.check_take_profit_exits(trader, "ts-tp", db=None)

        mock_ob.assert_not_called()
        trader.sell_position.assert_not_called()

    def test_no_positions_is_noop(self):
        """Empty position list → nothing happens."""
        trader = self._make_trader()

        with patch("src.execution.order_manager._load_open_no_positions", return_value=[]):
            self.om.check_take_profit_exits(trader, "ts-tp", db=None)

        trader.sell_position.assert_not_called()

    def test_position_without_predicted_price_is_skipped(self):
        """Fills missing predicted_price are skipped safely."""
        token = "tok-tp-4"
        fill = _make_fill(token)
        fill["predicted_price"] = None
        trader = self._make_trader()

        with patch("src.execution.order_manager._load_open_no_positions", return_value=[fill]), \
             patch("src.data.polymarket.get_orderbook"):
            self.om.check_take_profit_exits(trader, "ts-tp", db=None)

        trader.sell_position.assert_not_called()

    def test_empty_bids_skips_position(self):
        """No bids in orderbook → position skipped, no sell."""
        token = "tok-tp-5"
        fill = _make_fill(token, predicted_price=95)
        trader = self._make_trader()

        with patch("src.data.polymarket.get_orderbook",
                   return_value={"bids": []}), \
             patch("src.execution.order_manager._load_open_no_positions", return_value=[fill]):
            self.om.check_take_profit_exits(trader, "ts-tp", db=None)

        trader.sell_position.assert_not_called()

    def test_404_market_resolved_closes_db_positions(self):
        """Orderbook returns 404 → market resolved, DB positions closed."""
        token = "tok-tp-6"
        fill = _make_fill(token, predicted_price=95)
        trader = self._make_trader()
        db = MagicMock()
        db.close_positions_by_token.return_value = 1

        with patch("src.data.polymarket.get_orderbook",
                   side_effect=Exception("404 not found")), \
             patch("src.execution.order_manager._load_open_no_positions", return_value=[fill]):
            self.om.check_take_profit_exits(trader, "ts-tp", db=db)

        db.close_positions_by_token.assert_called_once_with(token)
        trader.sell_position.assert_not_called()

    def test_balance_zero_error_marks_sold_and_cleans_db(self):
        """sell_position raises balance=0 error → token marked sold, DB cleaned."""
        token = "tok-tp-7"
        fill = _make_fill(token, predicted_price=95)
        trader = self._make_trader()
        trader.sell_position.side_effect = Exception("balance 0 not enough")
        db = MagicMock()
        db.close_positions_by_token.return_value = 1

        with patch("src.data.polymarket.get_orderbook",
                   return_value={"bids": [{"price": "0.93"}]}), \
             patch("src.execution.order_manager._load_open_no_positions", return_value=[fill]):
            self.om.check_take_profit_exits(trader, "ts-tp", db=db)

        assert token in self.om._sold_positions
        db.close_positions_by_token.assert_called_once_with(token)

    def test_sell_calls_record_and_append(self):
        """Successful sell calls _record_sell_in_db and _append_live_trade."""
        token = "tok-tp-8"
        fill = _make_fill(token, predicted_price=90, price_cents=75)
        # target = 90 - 2 = 88; bid 88 → should sell
        trader = self._make_trader(sell_result=("sell-tp-8", 88))
        db = MagicMock()

        with patch("src.data.polymarket.get_orderbook",
                   return_value={"bids": [{"price": "0.88"}]}), \
             patch("src.execution.order_manager._load_open_no_positions", return_value=[fill]), \
             patch("src.execution.order_manager._record_sell_in_db") as mock_record,\
             patch("src.scripts.run._append_live_trade") as mock_append:
            self.om.check_take_profit_exits(trader, "ts-tp", db=db)

        mock_record.assert_called_once()
        mock_append.assert_called_once()
        db.close_positions_by_token.assert_called_once_with(token)

    def test_risk_manager_pnl_recorded_on_sell(self):
        """risk_manager.record_pnl is called after a successful take-profit sell."""
        token = "tok-tp-9"
        fill = _make_fill(token, predicted_price=95, price_cents=80)
        # target = 93; bid 93 → sell at 93c; entry 80c; shares = 5.0/0.80 = 6.25
        trader = self._make_trader(sell_result=("sell-tp-9", 93))
        risk = MagicMock()

        with patch("src.data.polymarket.get_orderbook",
                   return_value={"bids": [{"price": "0.93"}]}), \
             patch("src.execution.order_manager._load_open_no_positions", return_value=[fill]), \
             patch("src.execution.order_manager._record_sell_in_db"), \
             patch("src.scripts.run._append_live_trade"):
            self.om.check_take_profit_exits(trader, "ts-tp", db=None, risk_manager=risk)

        risk.record_pnl.assert_called_once()
        pnl_arg = risk.record_pnl.call_args[0][0]
        # PnL = (93-80)/100 * 6.25 = 0.8125
        assert abs(pnl_arg - 0.8125) < 0.01

    def test_trigger_format_starts_with_take_profit(self):
        """The trade trigger string must start with 'take_profit@'."""
        token = "tok-tp-10"
        fill = _make_fill(token, predicted_price=95, price_cents=80)
        trader = self._make_trader(sell_result=("sell-tp-10", 93))

        with patch("src.data.polymarket.get_orderbook",
                   return_value={"bids": [{"price": "0.93"}]}), \
             patch("src.execution.order_manager._load_open_no_positions", return_value=[fill]), \
             patch("src.execution.order_manager._record_sell_in_db"), \
             patch("src.scripts.run._append_live_trade") as mock_append:
            self.om.check_take_profit_exits(trader, "ts-tp", db=None)

        trade_row = mock_append.call_args[0][0]
        assert trade_row["trigger"].startswith("take_profit@")

    def test_multiple_fills_for_same_token_aggregated(self):
        """Multiple fills (partial fills) for same token are aggregated before sell."""
        token = "tok-tp-12"
        fills = [
            _make_fill(token, predicted_price=95, price_cents=80, size_eur=2.5),
            _make_fill(token, predicted_price=95, price_cents=82, size_eur=2.5),
        ]
        # total_shares = 2.5/0.80 + 2.5/0.82 ≈ 3.125 + 3.048 = 6.173
        trader = self._make_trader(sell_result=("sell-tp-12", 93))

        with patch("src.data.polymarket.get_orderbook",
                   return_value={"bids": [{"price": "0.93"}]}), \
             patch("src.execution.order_manager._load_open_no_positions", return_value=fills), \
             patch("src.execution.order_manager._record_sell_in_db"), \
             patch("src.scripts.run._append_live_trade"):
            self.om.check_take_profit_exits(trader, "ts-tp", db=None)

        trader.sell_position.assert_called_once()
        call_args = trader.sell_position.call_args[0]
        assert call_args[0] == token
        total_shares = call_args[1]
        assert abs(total_shares - 6.173) < 0.01

    def test_generic_orderbook_error_skips_position(self):
        """Non-404 orderbook error → position skipped (not sold, not errored)."""
        token = "tok-tp-13"
        fill = _make_fill(token, predicted_price=95)
        trader = self._make_trader()

        with patch("src.data.polymarket.get_orderbook",
                   side_effect=Exception("connection timeout")), \
             patch("src.execution.order_manager._load_open_no_positions", return_value=[fill]):
            self.om.check_take_profit_exits(trader, "ts-tp", db=None)

        trader.sell_position.assert_not_called()
        assert token not in self.om._sold_positions

    def test_bid_clamped_to_minimum_1_cent(self):
        """Extremely low bid price is clamped to 1c minimum."""
        token = "tok-tp-14"
        fill = _make_fill(token, predicted_price=2, price_cents=50)
        # target = 2 - 2 = 0; bid clamped to 1 → 1 >= 0 → sell
        trader = self._make_trader(sell_result=("sell-tp-14", 1))

        with patch("src.data.polymarket.get_orderbook",
                   return_value={"bids": [{"price": "0.001"}]}), \
             patch("src.execution.order_manager._load_open_no_positions", return_value=[fill]), \
             patch("src.execution.order_manager._record_sell_in_db"), \
             patch("src.scripts.run._append_live_trade"):
            self.om.check_take_profit_exits(trader, "ts-tp", db=None)

        trader.sell_position.assert_called_once()

    def test_generic_sell_exception_logs_warning_no_sold(self):
        """Generic sell exception is handled — token not marked sold (retry next poll)."""
        token = "tok-tp-15"
        fill = _make_fill(token, predicted_price=95)
        trader = self._make_trader()
        trader.sell_position.side_effect = Exception("unexpected exchange error")

        with patch("src.data.polymarket.get_orderbook",
                   return_value={"bids": [{"price": "0.93"}]}), \
             patch("src.execution.order_manager._load_open_no_positions", return_value=[fill]):
            self.om.check_take_profit_exits(trader, "ts-tp", db=None)

        assert token not in self.om._sold_positions


# ===========================================================================
# manual_sell_position
# ===========================================================================

class TestManualSellPosition:
    """Operator-triggered immediate sell of an open position."""

    @pytest.fixture(autouse=True)
    def _reset_om(self):
        self.om = _make_om()

    def _make_trader(self, sell_result=("sell-id-1", 68)):
        trader = MagicMock()
        trader.sell_position_immediate.return_value = sell_result
        return trader

    def test_sells_full_size_and_records(self):
        """A fill closes the DB rows, marks the token sold, and records a manual trade."""
        token = "tok-m-1"
        fill = _make_fill(token, price_cents=80)
        fill["side"] = "NO"
        trader = self._make_trader(sell_result=("sell-m-1", 90))
        mock_db = MagicMock()
        mock_db.get_open_position_by_token.return_value = [fill]
        mock_db.close_positions_by_token.return_value = 1

        with patch("src.execution.order_manager._record_sell_in_db"), \
             patch.object(src.scripts.run, "_append_live_trade") as appended:
            result = self.om.manual_sell_position(trader, token, "ts-m", db=mock_db)

        assert result["status"] == "sold"
        assert result["order_id"] == "sell-m-1"
        assert result["sell_price_cents"] == 90
        trader.sell_position_immediate.assert_called_once()
        assert trader.sell_position_immediate.call_args[0][0] == token
        assert token in self.om._sold_positions
        mock_db.close_positions_by_token.assert_called_with(token)
        # PnL = (90 - 80)/100 * (5/0.80 shares) = 0.10 * 6.25 = 0.625
        assert result["pnl"] == pytest.approx(0.625)
        record = appended.call_args[0][0]
        assert record["outcome"] == "sold"
        assert record["trigger"].startswith("manual@")
        assert record["entry_side"] == "NO"

    def test_not_found_when_no_open_fills(self):
        """No open fills for the token → not_found, no sell attempted."""
        trader = self._make_trader()
        mock_db = MagicMock()
        mock_db.get_open_position_by_token.return_value = []

        result = self.om.manual_sell_position(trader, "missing", "ts-m", db=mock_db)

        assert result["status"] == "not_found"
        trader.sell_position_immediate.assert_not_called()

    def test_already_sold_token_is_skipped(self):
        """A token already in _sold_positions is not sold again."""
        token = "tok-m-2"
        self.om._sold_positions.add(token)
        trader = self._make_trader()

        result = self.om.manual_sell_position(trader, token, "ts-m", db=MagicMock())

        assert result["status"] == "already_sold"
        trader.sell_position_immediate.assert_not_called()

    def test_cross_process_not_found_when_db_row_gone(self):
        """Fresh process (_sold_positions empty) but the bot already closed the DB
        row: the DB lookup is the real cross-process guard, so we return not_found
        instead of attempting a duplicate sell."""
        token = "tok-m-5"
        assert token not in self.om._sold_positions  # fresh process
        trader = self._make_trader()
        mock_db = MagicMock()
        mock_db.get_open_position_by_token.return_value = []  # row already removed by the bot

        result = self.om.manual_sell_position(trader, token, "ts-m", db=mock_db)

        assert result["status"] == "not_found"
        trader.sell_position_immediate.assert_not_called()
        mock_db.close_positions_by_token.assert_not_called()

    def test_no_fill_records_partial_and_returns_no_fill(self):
        """An unmatched/cancelled order returns no_fill and tracks any partial fill."""
        token = "tok-m-3"
        fill = _make_fill(token)
        fill["side"] = "NO"
        trader = self._make_trader(sell_result=(None, "cancelled-order-7"))
        trader.get_order_fill_size.return_value = 2.0
        mock_db = MagicMock()
        mock_db.get_open_position_by_token.return_value = [fill]

        result = self.om.manual_sell_position(trader, token, "ts-m", db=mock_db)

        assert result["status"] == "no_fill"
        assert token not in self.om._sold_positions
        assert self.om._partial_fill_shares[token] == 2.0
        mock_db.close_positions_by_token.assert_not_called()

    def test_yes_position_carries_entry_side(self):
        """A YES holding records entry_side=YES so the closed list labels it correctly."""
        token = "tok-m-4"
        fill = _make_fill(token, price_cents=40)
        fill["side"] = "YES"
        trader = self._make_trader(sell_result=("sell-m-4", 55))
        mock_db = MagicMock()
        mock_db.get_open_position_by_token.return_value = [fill]

        with patch("src.execution.order_manager._record_sell_in_db"), \
             patch.object(src.scripts.run, "_append_live_trade") as appended:
            result = self.om.manual_sell_position(trader, token, "ts-m", db=mock_db)

        assert result["status"] == "sold"
        assert appended.call_args[0][0]["entry_side"] == "YES"

    def test_balance_error_retries_with_avail_shares(self):
        """balance error on first call → retries with avail_shares, returns sold."""
        token = "tok-m-bal-1"
        fill = _make_fill(token, price_cents=80)
        fill["side"] = "NO"
        # First call raises balance error reporting 5_000_000 units (= 5 shares)
        trader = MagicMock()
        trader.sell_position_immediate.side_effect = [
            Exception("balance: 5000000, order amount: 8000000"),
            ("sell-bal-1", 85),
        ]
        mock_db = MagicMock()
        mock_db.get_open_position_by_token.return_value = [fill]

        with patch("src.execution.order_manager._record_sell_in_db"), \
             patch.object(src.scripts.run, "_append_live_trade"):
            result = self.om.manual_sell_position(trader, token, "ts-m", db=mock_db)

        assert result["status"] == "sold"
        assert trader.sell_position_immediate.call_count == 2
        # Second call should use avail_shares = floor(5_000_000 / 1_000_000) = 5
        second_call_shares = trader.sell_position_immediate.call_args_list[1][0][1]
        assert second_call_shares == 5

    def test_balance_error_zero_shares_closes_position(self):
        """balance error with 0 available shares closes the DB row, returns error."""
        token = "tok-m-bal-2"
        fill = _make_fill(token, price_cents=80)
        fill["side"] = "NO"
        trader = MagicMock()
        trader.sell_position_immediate.side_effect = Exception("balance: 0, order amount: 8000000")
        mock_db = MagicMock()
        mock_db.get_open_position_by_token.return_value = [fill]

        result = self.om.manual_sell_position(trader, token, "ts-m", db=mock_db)

        assert result["status"] == "error"
        mock_db.close_positions_by_token.assert_called_once_with(token)

    def test_non_balance_error_propagates(self):
        """Non-balance exceptions are re-raised unchanged."""
        token = "tok-m-bal-3"
        fill = _make_fill(token, price_cents=80)
        fill["side"] = "NO"
        trader = MagicMock()
        trader.sell_position_immediate.side_effect = Exception("network timeout")
        mock_db = MagicMock()
        mock_db.get_open_position_by_token.return_value = [fill]

        with pytest.raises(Exception, match="network timeout"):
            self.om.manual_sell_position(trader, token, "ts-m", db=mock_db)

    def test_jsonl_fallback_today_filled_record(self, tmp_path):
        """With db=None and a today-dated filled JSONL record, a sell is attempted."""
        import json
        from datetime import date
        token = "tok-jsonl-1"
        today = date.today().isoformat()
        jsonl = tmp_path / "live_trades.jsonl"
        record = {
            "no_token_id": token,
            "outcome": "filled",
            "end_date": today,
            "price_cents": 75,
            "shares": 6.0,
            "size_eur": 5.0,
            "side": "NO",
        }
        jsonl.write_text(json.dumps(record) + "\n")
        trader = self._make_trader(sell_result=("sell-j-1", 80))

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", jsonl), \
             patch("src.execution.order_manager._record_sell_in_db"), \
             patch.object(src.scripts.run, "_append_live_trade"):
            result = self.om.manual_sell_position(trader, token, today, db=None)

        assert result["status"] == "sold"
        trader.sell_position_immediate.assert_called_once()

    def test_jsonl_fallback_cross_day_excluded(self, tmp_path):
        """With db=None and only a prior-day filled record, not_found is returned."""
        import json
        token = "tok-jsonl-2"
        jsonl = tmp_path / "live_trades.jsonl"
        record = {
            "no_token_id": token,
            "outcome": "filled",
            "end_date": "2020-01-01",
            "price_cents": 75,
            "shares": 6.0,
            "size_eur": 5.0,
            "side": "NO",
        }
        jsonl.write_text(json.dumps(record) + "\n")
        trader = self._make_trader()

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", jsonl):
            result = self.om.manual_sell_position(trader, token, "2026-01-02", db=None)

        assert result["status"] == "not_found"
        trader.sell_position_immediate.assert_not_called()


# ===========================================================================
# _load_open_fills_for_token
# ===========================================================================

class TestLoadOpenFillsForToken:
    """The token-fills loader used to size a manual sell."""

    def test_db_path_returns_matching_fills_any_side(self):
        from src.execution.order_manager import _load_open_fills_for_token
        mock_db = MagicMock()
        mock_db.get_open_position_by_token.return_value = [
            {"no_token_id": "tok-a", "side": "YES", "price_cents": 40, "size_eur": 5.0},
        ]
        fills = _load_open_fills_for_token("tok-a", "2026-06-14", db=mock_db)
        assert len(fills) == 1
        assert fills[0]["side"] == "YES"
        mock_db.get_open_position_by_token.assert_called_once_with("tok-a")

    def test_jsonl_fallback_returns_todays_filled(self, tmp_path):
        from src.execution.order_manager import _load_open_fills_for_token
        today = datetime.now(timezone.utc).date().isoformat()
        f = tmp_path / "lt.jsonl"
        _write_jsonl(f, [
            {"no_token_id": "tok-x", "end_date": today, "outcome": "filled",
             "price_cents": 80, "size_eur": 5.0},
        ])
        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f):
            fills = _load_open_fills_for_token("tok-x", today, db=None)
        assert len(fills) == 1

    def test_jsonl_fallback_excludes_prior_day_record(self, tmp_path):
        """A settled prior-day 'filled' record must not be returned as sellable today."""
        from src.execution.order_manager import _load_open_fills_for_token
        today = datetime.now(timezone.utc).date().isoformat()
        f = tmp_path / "lt.jsonl"
        _write_jsonl(f, [
            {"no_token_id": "tok-old", "end_date": "2020-01-01", "outcome": "filled",
             "price_cents": 80, "size_eur": 5.0},
        ])
        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f):
            fills = _load_open_fills_for_token("tok-old", today, db=None)
        assert fills == []

    def test_jsonl_fallback_excludes_sold_token(self, tmp_path):
        from src.execution.order_manager import _load_open_fills_for_token
        today = datetime.now(timezone.utc).date().isoformat()
        f = tmp_path / "lt.jsonl"
        _write_jsonl(f, [
            {"no_token_id": "tok-s", "end_date": today, "outcome": "filled",
             "price_cents": 80, "size_eur": 5.0},
            {"no_token_id": "tok-s", "end_date": today, "outcome": "sold",
             "price_cents": 90, "size_eur": 5.0},
        ])
        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f):
            fills = _load_open_fills_for_token("tok-s", today, db=None)
        assert fills == []


# ===========================================================================
# get_open_position_by_token
# ===========================================================================

class TestGetOpenPositionByToken:
    """Database method for targeted token_id lookup to avoid full table scan."""

    def test_get_open_position_by_token_returns_matching_row(self):
        """Happy path: returns rows for the specified token_id."""
        from src.data.db import Database
        db = Database(":memory:")
        # Insert a trade first
        trade_id = db.insert_trade(
            ts="2026-06-14T12:00:00Z", station="KORD",
            ticker="KORD-2026-06-14-HIGH-32-36",
            bracket_low=32.0, bracket_high=36.0,
            side="NO", predicted_price=70, actual_price=71,
            predicted_edge=0.08, mode="live", capital_before=1000.0,
        )
        # Insert open positions
        db.open_position(
            trade_id=trade_id, station="KORD",
            ticker="KORD-2026-06-14-HIGH-32-36",
            token_id="tok-match", side="NO",
            order_id="ord-001", entry_price=70,
            shares=7.0, entry_ts="2026-06-14T12:01:00Z",
        )
        db.open_position(
            trade_id=trade_id, station="KORD",
            ticker="KORD-2026-06-14-HIGH-32-36",
            token_id="tok-other", side="YES",
            order_id="ord-002", entry_price=30,
            shares=10.0, entry_ts="2026-06-14T12:02:00Z",
        )
        # Query for specific token
        results = db.get_open_position_by_token("tok-match")
        assert len(results) == 1
        assert results[0]["token_id"] == "tok-match"
        assert results[0]["side"] == "NO"
        assert results[0]["order_id"] == "ord-001"

    def test_get_open_position_by_token_returns_empty_list_on_no_match(self):
        """No-match case: returns empty list when token_id does not exist."""
        from src.data.db import Database
        db = Database(":memory:")
        # Insert a trade
        trade_id = db.insert_trade(
            ts="2026-06-14T12:00:00Z", station="KORD",
            ticker="KORD-2026-06-14-HIGH-32-36",
            bracket_low=32.0, bracket_high=36.0,
            side="NO", predicted_price=70, actual_price=71,
            predicted_edge=0.08, mode="live", capital_before=1000.0,
        )
        # Insert one position
        db.open_position(
            trade_id=trade_id, station="KORD",
            ticker="KORD-2026-06-14-HIGH-32-36",
            token_id="tok-exists", side="NO",
            order_id="ord-001", entry_price=70,
            shares=7.0, entry_ts="2026-06-14T12:01:00Z",
        )
        # Query for non-existent token
        results = db.get_open_position_by_token("tok-does-not-exist")
        assert results == []

    def test_get_open_position_by_token_includes_trade_join_fields(self):
        """Result includes bracket_low, bracket_high, predicted_price from trades join."""
        from src.data.db import Database
        db = Database(":memory:")
        trade_id = db.insert_trade(
            ts="2026-06-14T12:00:00Z", station="KORD",
            ticker="KORD-2026-06-14-HIGH-32-36",
            bracket_low=32.0, bracket_high=36.0,
            side="NO", predicted_price=70, actual_price=71,
            predicted_edge=0.08, mode="live", capital_before=1000.0,
        )
        db.open_position(
            trade_id=trade_id, station="KORD",
            ticker="KORD-2026-06-14-HIGH-32-36",
            token_id="tok-join-test", side="NO",
            order_id="ord-001", entry_price=70,
            shares=7.0, entry_ts="2026-06-14T12:01:00Z",
        )
        results = db.get_open_position_by_token("tok-join-test")
        assert len(results) == 1
        assert results[0]["bracket_low"] == 32.0
        assert results[0]["bracket_high"] == 36.0
        assert results[0]["predicted_price"] == 70


# ===========================================================================
# Partial Fill Persistence
# ===========================================================================

class TestPartialFillPersistence:
    """Persist partial fills on no_fill path to survive process restart."""

    @pytest.fixture(autouse=True)
    def _reset_om(self):
        self.om = _make_om()

    def _make_trader(self, sell_result=(None, "cancelled-1")):
        trader = MagicMock()
        trader.sell_position_immediate.return_value = sell_result
        return trader

    def test_partial_fill_persisted_to_jsonl_on_no_fill(self, tmp_path):
        """When order is no_fill with partial > 0, append partial_fill record to JSONL."""
        from src.execution.order_manager import _load_open_fills_for_token
        token = "tok-pf-1"
        fill = _make_fill(token, price_cents=80)
        fill["side"] = "NO"
        today = datetime.now(timezone.utc).date().isoformat()
        f = tmp_path / "lt.jsonl"
        f.write_text("")  # empty file
        trader = self._make_trader(sell_result=(None, "cancelled-order-1"))
        trader.get_order_fill_size.return_value = 2.5
        mock_db = MagicMock()
        mock_db.get_open_position_by_token.return_value = [fill]

        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f), \
             patch.object(src.scripts.run, "_append_live_trade") as mock_append:
            result = self.om.manual_sell_position(trader, token, "ts-pf", db=mock_db)

        assert result["status"] == "no_fill"
        # Verify _append_live_trade was called with partial_fill outcome
        mock_append.assert_called_once()
        record = mock_append.call_args[0][0]
        assert record["outcome"] == "partial_fill"
        assert record["shares"] == 2.5
        assert record["no_token_id"] == token

    def test_partial_fills_reduce_next_retry_size(self, tmp_path):
        """_load_open_fills_for_token accounts for partial_fill records when sizing."""
        from src.execution.order_manager import _load_open_fills_for_token
        today = datetime.now(timezone.utc).date().isoformat()
        f = tmp_path / "lt.jsonl"
        # Original fill: 10 EUR at 80c = 12.5 shares
        # Partial sell: 5 shares already sold
        # Expected next retry: 7.5 shares = 6.0 EUR
        _write_jsonl(f, [
            {"no_token_id": "tok-pf", "end_date": today, "outcome": "filled",
             "price_cents": 80, "size_eur": 10.0},
            {"no_token_id": "tok-pf", "end_date": today, "outcome": "partial_fill",
             "shares": 5.0},
        ])
        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f):
            fills = _load_open_fills_for_token("tok-pf", today, db=None)

        assert len(fills) == 1
        # size_eur should be reduced: 10.0 * (1 - 5/12.5) = 10.0 * 0.6 = 6.0
        assert fills[0]["size_eur"] == pytest.approx(6.0, abs=0.01)

    def test_full_partial_fill_returns_empty(self, tmp_path):
        """When partial shares equal or exceed total shares, return empty list."""
        from src.execution.order_manager import _load_open_fills_for_token
        today = datetime.now(timezone.utc).date().isoformat()
        f = tmp_path / "lt.jsonl"
        # Fill: 10 EUR at 80c = 12.5 shares
        # Partial: 13 shares (more than total available)
        _write_jsonl(f, [
            {"no_token_id": "tok-full", "end_date": today, "outcome": "filled",
             "price_cents": 80, "size_eur": 10.0},
            {"no_token_id": "tok-full", "end_date": today, "outcome": "partial_fill",
             "shares": 13.0},
        ])
        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f):
            fills = _load_open_fills_for_token("tok-full", today, db=None)

        assert fills == []

    def test_multiple_partial_fills_accumulated(self, tmp_path):
        """Multiple partial_fill records accumulate before being subtracted from size."""
        from src.execution.order_manager import _load_open_fills_for_token
        today = datetime.now(timezone.utc).date().isoformat()
        f = tmp_path / "lt.jsonl"
        # Fill: 10 EUR at 100c = 10 shares
        # Partial 1: 3 shares
        # Partial 2: 2 shares
        # Expected remainder: 5 shares = 5 EUR
        _write_jsonl(f, [
            {"no_token_id": "tok-multi", "end_date": today, "outcome": "filled",
             "price_cents": 100, "size_eur": 10.0},
            {"no_token_id": "tok-multi", "end_date": today, "outcome": "partial_fill",
             "shares": 3.0},
            {"no_token_id": "tok-multi", "end_date": today, "outcome": "partial_fill",
             "shares": 2.0},
        ])
        with patch("src.execution.order_manager.LIVE_TRADES_JSONL", f):
            fills = _load_open_fills_for_token("tok-multi", today, db=None)

        assert len(fills) == 1
        assert fills[0]["size_eur"] == pytest.approx(5.0, abs=0.01)


# ===========================================================================
# reconcile_wallet_to_db
# ===========================================================================

def _make_jsonl_record(
    token_id: str,
    outcome: str = "filled",
    station: str = "KORD",
    bracket_low: float = 80.0,
    bracket_high: float = 81.0,
    side: str = "NO",
    order_id: str = "ord-rec-001",
    predicted_price: int = 85,
) -> dict:
    return {
        "asset_id": token_id,
        "outcome": outcome,
        "station": station,
        "ticker": f"{station}-test",
        "bracket_low": bracket_low,
        "bracket_high": bracket_high,
        "side": side,
        "order_id": order_id,
        "predicted_price": predicted_price,
        "ts": "2026-06-20T10:00:00Z",
        "edge_cents": 5,
        "size_eur": 5.0,
    }


class TestReconcileWalletToDb:
    """reconcile_wallet_to_db inserts DB rows for orphan wallet positions."""

    @pytest.fixture(autouse=True)
    def _reset_om(self):
        self.om = _make_om()

    def _make_db(self, existing_token_ids: list = None) -> MagicMock:
        """Return a mock db whose get_open_positions returns rows for given token_ids."""
        db = MagicMock()
        rows = []
        for tid in (existing_token_ids or []):
            rows.append({"token_id": tid, "no_token_id": tid})
        db.get_open_positions.return_value = rows
        db.get_trade_by_order_id.return_value = None  # no existing trade
        db.insert_trade.return_value = 42
        return db

    # ------------------------------------------------------------------
    # Case 1: token already in open_positions → skip
    # ------------------------------------------------------------------

    def test_skips_token_already_in_open_positions(self, tmp_path):
        """Token A already has an open_positions row → no DB writes."""
        token_a = "tok-already-in-db"
        db = self._make_db(existing_token_ids=[token_a])
        wallet_pos = [{"asset_id": token_a, "size": 10.0, "avg_price": 0.82}]

        with patch("src.execution.order_manager._wallet_held_positions", return_value=wallet_pos):
            self.om.reconcile_wallet_to_db(db=db)

        db.insert_trade.assert_not_called()
        db.open_position.assert_not_called()

    # ------------------------------------------------------------------
    # Case 2: token in JSONL as 'timeout' → recovered
    # ------------------------------------------------------------------

    def test_recovers_orphan_from_timeout_jsonl_record(self, tmp_path):
        """Token B found in JSONL as 'timeout' → trade + open_position inserted."""
        token_b = "tok-timeout-orphan"
        db = self._make_db()
        wallet_pos = [{"asset_id": token_b, "size": 7.5, "avg_price": 0.81}]
        jsonl_record = _make_jsonl_record(token_b, outcome="timeout", order_id="ord-b-001")

        with patch("src.execution.order_manager._wallet_held_positions", return_value=wallet_pos), \
             patch("src.execution.order_manager.iter_rotated_jsonl", side_effect=lambda *a, **kw: iter([jsonl_record])):
            self.om.reconcile_wallet_to_db(db=db)

        db.insert_trade.assert_called_once()
        trade_kwargs = db.insert_trade.call_args[1]
        assert trade_kwargs["station"] == "KORD"
        assert trade_kwargs["outcome"] == "filled"
        assert trade_kwargs["order_id"] == "ord-b-001"
        # entry_price = max(1, min(99, round(0.81 * 100))) = 81
        assert trade_kwargs["actual_price"] == 81

        db.open_position.assert_called_once()
        pos_kwargs = db.open_position.call_args[1]
        assert pos_kwargs["token_id"] == token_b
        assert pos_kwargs["shares"] == pytest.approx(7.5)
        assert pos_kwargs["entry_price"] == 81
        assert pos_kwargs["side"] == "NO"

    def test_recovers_orphan_from_filled_jsonl_record(self, tmp_path):
        """Token found in JSONL as 'filled' is also recovered (not just 'timeout')."""
        token = "tok-filled-orphan"
        db = self._make_db()
        wallet_pos = [{"asset_id": token, "size": 5.0, "avg_price": 0.75}]
        jsonl_record = _make_jsonl_record(token, outcome="filled", order_id="ord-fill-001")

        with patch("src.execution.order_manager._wallet_held_positions", return_value=wallet_pos), \
             patch("src.execution.order_manager.iter_rotated_jsonl", side_effect=lambda *a, **kw: iter([jsonl_record])):
            self.om.reconcile_wallet_to_db(db=db)

        db.insert_trade.assert_called_once()
        db.open_position.assert_called_once()
        pos_kwargs = db.open_position.call_args[1]
        assert pos_kwargs["entry_price"] == 75  # round(0.75 * 100)

    def test_uses_wallet_shares_not_jsonl_shares(self, tmp_path):
        """Wallet size (authoritative) is used for shares, not JSONL size_eur."""
        token = "tok-auth-shares"
        db = self._make_db()
        # wallet says 12.0 shares; JSONL would imply different
        wallet_pos = [{"asset_id": token, "size": 12.0, "avg_price": 0.80}]
        jsonl_record = _make_jsonl_record(token, outcome="timeout", order_id="ord-auth-001")
        jsonl_record["size_eur"] = 5.0  # this would be ~6.25 shares at 80c

        with patch("src.execution.order_manager._wallet_held_positions", return_value=wallet_pos), \
             patch("src.execution.order_manager.iter_rotated_jsonl", side_effect=lambda *a, **kw: iter([jsonl_record])):
            self.om.reconcile_wallet_to_db(db=db)

        pos_kwargs = db.open_position.call_args[1]
        assert pos_kwargs["shares"] == pytest.approx(12.0)

    def test_synthetic_order_id_for_missing_order_id(self, tmp_path):
        """JSONL record with no order_id gets a synthetic orphan-recovery order_id."""
        token = "tok-no-orderid"
        db = self._make_db()
        wallet_pos = [{"asset_id": token, "size": 5.0, "avg_price": 0.80}]
        jsonl_record = _make_jsonl_record(token, outcome="filled")
        jsonl_record["order_id"] = ""  # no order_id

        with patch("src.execution.order_manager._wallet_held_positions", return_value=wallet_pos), \
             patch("src.execution.order_manager.iter_rotated_jsonl", side_effect=lambda *a, **kw: iter([jsonl_record])):
            self.om.reconcile_wallet_to_db(db=db)

        trade_kwargs = db.insert_trade.call_args[1]
        assert trade_kwargs["order_id"].startswith(f"orphan-recovery-{token[:12]}")

    def test_avg_price_clamped_to_1_cent_minimum(self, tmp_path):
        """avg_price near zero is clamped to minimum 1 cent."""
        token = "tok-price-clamp-low"
        db = self._make_db()
        wallet_pos = [{"asset_id": token, "size": 5.0, "avg_price": 0.001}]
        jsonl_record = _make_jsonl_record(token, outcome="timeout", order_id="ord-clamp-001")

        with patch("src.execution.order_manager._wallet_held_positions", return_value=wallet_pos), \
             patch("src.execution.order_manager.iter_rotated_jsonl", side_effect=lambda *a, **kw: iter([jsonl_record])):
            self.om.reconcile_wallet_to_db(db=db)

        pos_kwargs = db.open_position.call_args[1]
        assert pos_kwargs["entry_price"] == 1

    def test_avg_price_clamped_to_99_cent_maximum(self, tmp_path):
        """avg_price above 0.99 is clamped to 99 cents."""
        token = "tok-price-clamp-high"
        db = self._make_db()
        wallet_pos = [{"asset_id": token, "size": 5.0, "avg_price": 1.0}]
        jsonl_record = _make_jsonl_record(token, outcome="filled", order_id="ord-clamp-002")

        with patch("src.execution.order_manager._wallet_held_positions", return_value=wallet_pos), \
             patch("src.execution.order_manager.iter_rotated_jsonl", side_effect=lambda *a, **kw: iter([jsonl_record])):
            self.om.reconcile_wallet_to_db(db=db)

        pos_kwargs = db.open_position.call_args[1]
        assert pos_kwargs["entry_price"] == 99

    # ------------------------------------------------------------------
    # Case 3: no JSONL record → warn once per process
    # ------------------------------------------------------------------

    def test_warns_once_for_token_with_no_jsonl_history(self, tmp_path, caplog):
        """Token C with zero JSONL records emits WARNING once; no DB insert."""
        import logging
        token_c = "tok-no-history-abcdefghijklmn"
        db = self._make_db()
        wallet_pos = [{"asset_id": token_c, "size": 3.0, "avg_price": 0.70}]

        with patch("src.execution.order_manager._wallet_held_positions", return_value=wallet_pos), \
             patch("src.execution.order_manager.iter_rotated_jsonl", side_effect=lambda *a, **kw: iter([])), \
             caplog.at_level(logging.WARNING, logger="src.execution.order_manager"):
            self.om.reconcile_wallet_to_db(db=db)

        db.insert_trade.assert_not_called()
        db.open_position.assert_not_called()
        warning_messages = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert any("no JSONL history" in m for m in warning_messages)

    def test_warn_set_prevents_duplicate_warnings_for_same_token(self, tmp_path, caplog):
        """Process-local warn set prevents duplicate WARNING for same token."""
        import logging
        token_c = "tok-no-history-dedup-check12"
        db = self._make_db()
        wallet_pos = [{"asset_id": token_c, "size": 3.0, "avg_price": 0.70}]

        with patch("src.execution.order_manager._wallet_held_positions", return_value=wallet_pos), \
             patch("src.execution.order_manager.iter_rotated_jsonl", side_effect=lambda *a, **kw: iter([])), \
             caplog.at_level(logging.WARNING, logger="src.execution.order_manager"):
            # Call twice — warning should only appear once
            self.om.reconcile_wallet_to_db(db=db)
            self.om.reconcile_wallet_to_db(db=db)

        warning_count = sum(
            1 for r in caplog.records
            if r.levelno == logging.WARNING and "no JSONL history" in r.message
        )
        assert warning_count == 1

    # ------------------------------------------------------------------
    # Case 4: latest JSONL record is 'sold' → redemption ghost, skip
    # ------------------------------------------------------------------

    def test_skips_token_whose_latest_jsonl_record_is_sold(self, tmp_path):
        """Token D: latest JSONL record is 'sold' → redemption ghost, no DB insert."""
        token_d = "tok-ghost-sold"
        db = self._make_db()
        wallet_pos = [{"asset_id": token_d, "size": 5.0, "avg_price": 0.99}]
        # Two records — first filled, then sold; iter_rotated_jsonl returns oldest-first
        jsonl_records = [
            _make_jsonl_record(token_d, outcome="filled", order_id="ord-d-001"),
            _make_jsonl_record(token_d, outcome="sold", order_id="ord-d-001"),
        ]

        with patch("src.execution.order_manager._wallet_held_positions", return_value=wallet_pos), \
             patch("src.execution.order_manager.iter_rotated_jsonl", side_effect=lambda *a, **kw: iter(jsonl_records)):
            self.om.reconcile_wallet_to_db(db=db)

        db.insert_trade.assert_not_called()
        db.open_position.assert_not_called()

    # ------------------------------------------------------------------
    # Miscellaneous / edge cases
    # ------------------------------------------------------------------

    def test_noop_when_db_is_none(self):
        """No DB provided → method returns immediately without touching wallet."""
        with patch("src.execution.order_manager._wallet_held_positions") as mock_wallet:
            self.om.reconcile_wallet_to_db(db=None)
        mock_wallet.assert_not_called()

    def test_noop_when_wallet_is_empty(self):
        """Empty wallet → no JSONL scan, no DB writes."""
        db = self._make_db()
        with patch("src.execution.order_manager._wallet_held_positions", return_value=[]), \
             patch("src.execution.order_manager.iter_rotated_jsonl") as mock_jsonl:
            self.om.reconcile_wallet_to_db(db=db)
        mock_jsonl.assert_not_called()

    def test_skips_trade_insert_when_trade_row_already_exists(self, tmp_path):
        """Existing trade row for the order_id → insert_trade not called again."""
        token = "tok-existing-trade"
        db = self._make_db()
        # DB says a trade row with this order_id already exists
        db.get_trade_by_order_id.return_value = {"id": 99}
        wallet_pos = [{"asset_id": token, "size": 5.0, "avg_price": 0.80}]
        jsonl_record = _make_jsonl_record(token, outcome="filled", order_id="ord-existing-001")

        with patch("src.execution.order_manager._wallet_held_positions", return_value=wallet_pos), \
             patch("src.execution.order_manager.iter_rotated_jsonl", side_effect=lambda *a, **kw: iter([jsonl_record])):
            self.om.reconcile_wallet_to_db(db=db)

        db.insert_trade.assert_not_called()
        db.open_position.assert_called_once()
        pos_kwargs = db.open_position.call_args[1]
        assert pos_kwargs["trade_id"] == 99

    def test_latest_record_wins_when_multiple_records_for_token(self, tmp_path):
        """When multiple records exist for a token, the *latest* (last) is used."""
        token = "tok-multi-record"
        db = self._make_db()
        wallet_pos = [{"asset_id": token, "size": 6.0, "avg_price": 0.78}]
        # First record: timeout; second record (latest): filled — should use 'filled'
        jsonl_records = [
            _make_jsonl_record(token, outcome="timeout", order_id="ord-first", station="KDTW"),
            _make_jsonl_record(token, outcome="filled", order_id="ord-last", station="KORD"),
        ]

        with patch("src.execution.order_manager._wallet_held_positions", return_value=wallet_pos), \
             patch("src.execution.order_manager.iter_rotated_jsonl", side_effect=lambda *a, **kw: iter(jsonl_records)):
            self.om.reconcile_wallet_to_db(db=db)

        trade_kwargs = db.insert_trade.call_args[1]
        assert trade_kwargs["order_id"] == "ord-last"
        assert trade_kwargs["station"] == "KORD"


# ===========================================================================
# Integration test: reconcile_wallet_to_db with real DB + JSONL
# ===========================================================================

class TestReconcileWalletToDbIntegration:
    """Integration test: real in-memory DB + real JSONL file for KORD 80-81."""

    @pytest.fixture(autouse=True)
    def _reset_om(self):
        self.om = _make_om()

    def test_kord_80_81_token_inserted_into_open_positions(self, tmp_path):
        """Load a 2026-06-20 JSONL record + mock wallet with KORD 80-81 token →
        assert one open_positions row inserted with correct station/bracket."""
        from src.data.db import Database

        kord_token = "0x1234567890abcdef1234567890abcdef"

        # Create a real in-memory database.
        db = Database(":memory:")

        # Write a JSONL file with a timeout record for the KORD 80-81 token.
        jsonl_path = tmp_path / "live_trades.2026-06-20.jsonl"
        record = {
            "asset_id": kord_token,
            "outcome": "timeout",
            "station": "KORD",
            "ticker": "KORD-2026-06-20-HIGH-80-81",
            "bracket_low": 80.0,
            "bracket_high": 81.0,
            "side": "NO",
            "order_id": "ord-kord-80-81-001",
            "predicted_price": 85,
            "ts": "2026-06-20T10:00:00Z",
            "edge_cents": 7,
            "size_eur": 10.0,
        }
        jsonl_path.write_text(json.dumps(record) + "\n")

        # Mock wallet holding that token.
        wallet_pos = [{"asset_id": kord_token, "size": 14.5, "avg_price": 0.81}]

        with patch("src.execution.order_manager._wallet_held_positions", return_value=wallet_pos), \
             patch("src.execution.order_manager.LIVE_TRADES_JSONL", tmp_path / "live_trades.jsonl"), \
             patch("src.utils.log_rotation.rotated_sources",
                   return_value=[jsonl_path]):
            self.om.reconcile_wallet_to_db(db=db)

        # Assert exactly one open_positions row was inserted.
        positions = db.get_open_positions()
        assert len(positions) == 1
        pos = positions[0]
        assert pos["station"] == "KORD"
        assert pos["bracket_low"] == pytest.approx(80.0)
        assert pos["bracket_high"] == pytest.approx(81.0)
        assert pos["side"] == "NO"
        assert pos["token_id"] == kord_token
        assert pos["shares"] == pytest.approx(14.5)
        assert pos["entry_price"] == 81  # max(1, min(99, round(0.81*100)))


# ---------------------------------------------------------------------------
# _wallet_held_token_ids() / _wallet_held_positions() -- issue #1510: the
# Data API v1 /positions endpoint was retired (410 Gone, 2026-11-02).
# These tests exercise the real network-parsing code against the v2
# envelope shape, rather than patching the functions themselves (as the
# reconciliation tests above do).
# ---------------------------------------------------------------------------

class _FakeWalletResp:
    def __init__(self, payload, status_ok=True, status_code=None, headers=None):
        self._payload = payload
        # status_code drives raise_for_status(), matching real httpx
        # semantics (>= 400 raises). status_ok is kept for the pre-#1523
        # tests that only cared about ok-vs-error, not the specific code.
        self.status_code = status_code if status_code is not None else (200 if status_ok else 500)
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"simulated HTTP error {self.status_code}")

    def json(self):
        return self._payload


def _v2_envelope(rows):
    return {"data": rows, "pagination": {"limit": 100, "offset": 0, "has_more": False, "next_cursor": None}}


class TestWalletHeldTokenIdsV2Migration:
    """_wallet_held_token_ids() against the v2 /positions envelope."""

    @pytest.fixture(autouse=True)
    def _clear_wallet_positions_cache(self):
        """Issue #1523 added a short-TTL cache shared by the fetch helper --
        clear it before every test so each test's mocked httpx.get response
        is actually exercised, not a prior test's cached result."""
        import src.execution.order_manager as om
        om._wallet_positions_cache.clear()
        yield
        om._wallet_positions_cache.clear()

    def test_returns_non_redeemable_token_ids(self, monkeypatch):
        import src.execution.order_manager as om

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "1" * 40)
        rows = [
            {"token_id": "tok-open", "current_size": 5.0, "avg_price": 0.42, "redeemable": False},
            {"token_id": "tok-redeemable", "current_size": 3.0, "avg_price": 0.90, "redeemable": True},
        ]
        with patch("httpx.get", return_value=_FakeWalletResp(_v2_envelope(rows))) as mock_get:
            held = om._wallet_held_token_ids()

        assert held == {"tok-open"}
        url = mock_get.call_args[0][0]
        assert "/v2/positions" in url
        assert "status=OPEN" in url
        assert "filter_type=TOKENS" in url
        assert "filter_amount=0.01" in url

    def test_empty_data_list_returns_empty_set(self, monkeypatch):
        import src.execution.order_manager as om

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "1" * 40)
        with patch("httpx.get", return_value=_FakeWalletResp(_v2_envelope([]))):
            assert om._wallet_held_token_ids() == set()

    def test_malformed_response_degrades_to_empty_not_crash(self, monkeypatch, caplog):
        """A response missing the 'data' envelope key (e.g. a schema we don't
        recognize) must log a warning and skip reconciliation -- same as any
        other wallet-fetch failure -- never crash and never be silently
        treated as evidence the wallet is empty without a trace."""
        import logging
        import src.execution.order_manager as om

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "1" * 40)
        with patch("httpx.get", return_value=_FakeWalletResp({"unexpected": "shape"})):
            with caplog.at_level(logging.WARNING):
                held = om._wallet_held_token_ids()

        assert held == set()
        assert any("wallet fetch failed" in r.message for r in caplog.records)

    def test_non_list_data_field_degrades_to_empty(self, monkeypatch):
        import src.execution.order_manager as om

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "1" * 40)
        with patch("httpx.get", return_value=_FakeWalletResp({"data": "not-a-list"})):
            assert om._wallet_held_token_ids() == set()

    def test_http_error_degrades_to_empty(self, monkeypatch):
        import src.execution.order_manager as om

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "1" * 40)
        with patch("httpx.get", return_value=_FakeWalletResp({}, status_ok=False)):
            assert om._wallet_held_token_ids() == set()

    def test_no_wallet_env_var_returns_empty_without_network_call(self, monkeypatch):
        import src.execution.order_manager as om

        monkeypatch.delenv("POLYMARKET_DEPOSIT_WALLET", raising=False)
        with patch("httpx.get", side_effect=AssertionError("should not call network")):
            assert om._wallet_held_token_ids() == set()


class TestWalletHeldPositionsV2Migration:
    """_wallet_held_positions() against the v2 /positions envelope."""

    @pytest.fixture(autouse=True)
    def _clear_wallet_positions_cache(self):
        import src.execution.order_manager as om
        om._wallet_positions_cache.clear()
        yield
        om._wallet_positions_cache.clear()

    def test_returns_size_and_price_from_v2_fields(self, monkeypatch):
        import src.execution.order_manager as om

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "1" * 40)
        rows = [
            {
                "token_id": "tok-open",
                "current_size": 12.5,
                "total_size": 40.0,  # lifetime purchased -- must NOT be used
                "avg_price": 0.37,
                "redeemable": False,
            },
        ]
        with patch("httpx.get", return_value=_FakeWalletResp(_v2_envelope(rows))):
            positions = om._wallet_held_positions()

        assert positions == [{"asset_id": "tok-open", "size": pytest.approx(12.5), "avg_price": pytest.approx(0.37)}]

    def test_excludes_redeemable_positions(self, monkeypatch):
        import src.execution.order_manager as om

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "1" * 40)
        rows = [
            {"token_id": "tok-settled", "current_size": 8.0, "avg_price": 0.95, "redeemable": True},
        ]
        with patch("httpx.get", return_value=_FakeWalletResp(_v2_envelope(rows))):
            assert om._wallet_held_positions() == []

    def test_empty_data_list_returns_empty_list(self, monkeypatch):
        import src.execution.order_manager as om

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "1" * 40)
        with patch("httpx.get", return_value=_FakeWalletResp(_v2_envelope([]))):
            assert om._wallet_held_positions() == []

    def test_malformed_response_degrades_to_empty_not_crash(self, monkeypatch, caplog):
        import logging
        import src.execution.order_manager as om

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "1" * 40)
        with patch("httpx.get", return_value=_FakeWalletResp([1, 2, 3])):
            with caplog.at_level(logging.WARNING):
                positions = om._wallet_held_positions()

        assert positions == []
        assert any("wallet fetch failed" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# Issue #1523: dedupe the per-poll double-fetch + 429-specific backoff retry.
# ---------------------------------------------------------------------------

class TestWalletPositionsFetchDedupeAndBackoff:
    """_fetch_wallet_positions_raw(): shared cache + 429-only retry."""

    @pytest.fixture(autouse=True)
    def _clear_wallet_positions_cache(self):
        import src.execution.order_manager as om
        om._wallet_positions_cache.clear()
        yield
        om._wallet_positions_cache.clear()

    def test_one_http_call_per_poll_across_both_callers(self, monkeypatch):
        """_wallet_held_token_ids() (reconcile_timeout_fills) and
        _wallet_held_positions() (reconcile_wallet_to_db) both run once per
        poll -- the second call must be served from cache, not a second
        HTTP request (the #1523 root cause: 2 calls/poll tripping the 429
        rate limit)."""
        import src.execution.order_manager as om

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "1" * 40)
        rows = [{"token_id": "tok-open", "current_size": 5.0, "avg_price": 0.42, "redeemable": False}]
        with patch("httpx.get", return_value=_FakeWalletResp(_v2_envelope(rows))) as mock_get:
            held = om._wallet_held_token_ids()
            positions = om._wallet_held_positions()

        assert mock_get.call_count == 1
        assert held == {"tok-open"}
        assert positions == [{"asset_id": "tok-open", "size": pytest.approx(5.0), "avg_price": pytest.approx(0.42)}]

    def test_429_then_200_on_retry_succeeds(self, monkeypatch):
        import src.execution.order_manager as om

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "1" * 40)
        rows = [{"token_id": "tok-open", "current_size": 1.0, "avg_price": 0.5, "redeemable": False}]
        responses = [
            _FakeWalletResp({}, status_code=429, headers={"Retry-After": "0"}),
            _FakeWalletResp(_v2_envelope(rows)),
        ]
        with patch("httpx.get", side_effect=responses) as mock_get:
            held = om._wallet_held_token_ids()

        assert mock_get.call_count == 2
        assert held == {"tok-open"}

    def test_429_persisting_through_retry_degrades_safely(self, monkeypatch, caplog):
        """Both attempts return 429 -- no infinite retry loop, degrades to
        the same empty-set + logged-warning behavior as any other failure."""
        import logging
        import src.execution.order_manager as om

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "1" * 40)
        responses = [
            _FakeWalletResp({}, status_code=429, headers={"Retry-After": "0"}),
            _FakeWalletResp({}, status_code=429, headers={"Retry-After": "0"}),
        ]
        with patch("httpx.get", side_effect=responses) as mock_get:
            with caplog.at_level(logging.WARNING):
                held = om._wallet_held_token_ids()

        assert mock_get.call_count == 2
        assert held == set()
        assert any("wallet fetch failed" in r.message for r in caplog.records)

    def test_429_without_retry_after_header_uses_fixed_delay(self, monkeypatch):
        """No Retry-After header -> falls back to the fixed default delay
        (and still only retries once)."""
        import src.execution.order_manager as om

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "1" * 40)
        rows = [{"token_id": "tok-open", "current_size": 1.0, "avg_price": 0.5, "redeemable": False}]
        responses = [
            _FakeWalletResp({}, status_code=429),  # no headers at all
            _FakeWalletResp(_v2_envelope(rows)),
        ]
        sleep_calls = []
        with patch("httpx.get", side_effect=responses), \
             patch("src.execution.order_manager.time.sleep", side_effect=lambda s: sleep_calls.append(s)):
            held = om._wallet_held_token_ids()

        assert held == {"tok-open"}
        assert sleep_calls == [om._DEFAULT_429_RETRY_DELAY_SECONDS]

    def test_non_429_http_error_not_retried(self, monkeypatch):
        """A real error like 500 must fail fast -- no retry, same as today."""
        import src.execution.order_manager as om

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "1" * 40)
        with patch("httpx.get", return_value=_FakeWalletResp({}, status_code=500)) as mock_get:
            held = om._wallet_held_token_ids()

        assert mock_get.call_count == 1
        assert held == set()

    def test_timeout_not_retried(self, monkeypatch, caplog):
        """A network timeout must fail fast -- no retry, same as today."""
        import logging
        import httpx
        import src.execution.order_manager as om

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "1" * 40)
        with patch("httpx.get", side_effect=httpx.TimeoutException("timed out")) as mock_get:
            with caplog.at_level(logging.WARNING):
                positions = om._wallet_held_positions()

        assert mock_get.call_count == 1
        assert positions == []
        assert any("wallet fetch failed" in r.message for r in caplog.records)

    def test_cache_expires_after_ttl(self, monkeypatch):
        """Once the cache entry is older than the TTL, the next call fetches
        again -- the dedupe is poll-scoped, not permanent-for-the-process."""
        import src.execution.order_manager as om

        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0x" + "1" * 40)
        rows = [{"token_id": "tok-open", "current_size": 1.0, "avg_price": 0.5, "redeemable": False}]
        with patch("httpx.get", return_value=_FakeWalletResp(_v2_envelope(rows))) as mock_get:
            om._wallet_held_token_ids()
            # Simulate the next poll by backdating the cached fetch time
            # past the TTL instead of sleeping in the test.
            wallet = "0x" + "1" * 40
            fetched_at, data = om._wallet_positions_cache[wallet]
            om._wallet_positions_cache[wallet] = (
                fetched_at - om._WALLET_POSITIONS_CACHE_TTL_SECONDS - 1, data,
            )
            om._wallet_held_positions()

        assert mock_get.call_count == 2


# ===========================================================================
# Pilot token exclusion (issue #1554): the H4 favourite-rule pilot's live
# wallet holdings must never be touched by the existing live-trading
# machinery -- never flagged as orphans, never inserted into trades/
# open_positions, never sold.
# ===========================================================================

class TestWalletHeldHelpersExcludePilotTokens:
    """_wallet_held_token_ids(db) / _wallet_held_positions(db) ignore any
    token_id tracked by a mode='live' fav_pilot_orders row."""

    def _db_with_pilot_tokens(self, tokens: set) -> MagicMock:
        db = MagicMock()
        db.fav_pilot_live_token_ids.return_value = tokens
        return db

    def test_wallet_held_token_ids_excludes_pilot_tokens(self, monkeypatch):
        from src.execution import order_manager as om_mod
        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0xwallet")
        wallet_rows = [
            {"token_id": "tok-pilot", "redeemable": False},
            {"token_id": "tok-manual", "redeemable": False},
        ]
        db = self._db_with_pilot_tokens({"tok-pilot"})
        with patch.object(om_mod, "_fetch_wallet_positions_raw", return_value=wallet_rows):
            held = om_mod._wallet_held_token_ids(db)
        assert held == {"tok-manual"}

    def test_wallet_held_token_ids_no_db_excludes_nothing(self, monkeypatch):
        from src.execution import order_manager as om_mod
        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0xwallet")
        wallet_rows = [{"token_id": "tok-pilot", "redeemable": False}]
        with patch.object(om_mod, "_fetch_wallet_positions_raw", return_value=wallet_rows):
            held = om_mod._wallet_held_token_ids(None)
        assert held == {"tok-pilot"}

    def test_wallet_held_positions_excludes_pilot_tokens(self, monkeypatch):
        from src.execution import order_manager as om_mod
        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0xwallet")
        wallet_rows = [
            {"token_id": "tok-pilot", "redeemable": False, "current_size": 5.0, "avg_price": 0.85},
            {"token_id": "tok-manual", "redeemable": False, "current_size": 3.0, "avg_price": 0.80},
        ]
        db = self._db_with_pilot_tokens({"tok-pilot"})
        with patch.object(om_mod, "_fetch_wallet_positions_raw", return_value=wallet_rows):
            positions = om_mod._wallet_held_positions(db)
        assert [p["asset_id"] for p in positions] == ["tok-manual"]

    def test_pilot_live_token_ids_lookup_failure_excludes_nothing(self, monkeypatch):
        """A failed lookup degrades to 'exclude nothing' (the pre-#1554
        behaviour), never raises."""
        from src.execution import order_manager as om_mod
        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0xwallet")
        wallet_rows = [{"token_id": "tok-x", "redeemable": False}]
        db = MagicMock()
        db.fav_pilot_live_token_ids.side_effect = RuntimeError("db error")
        with patch.object(om_mod, "_fetch_wallet_positions_raw", return_value=wallet_rows):
            held = om_mod._wallet_held_token_ids(db)
        assert held == {"tok-x"}


class TestReconcileWalletToDbExcludesPilotTokens:
    """reconcile_wallet_to_db must never flag a pilot live token as an
    orphan, and never insert a trades/open_positions row for it."""

    @pytest.fixture(autouse=True)
    def _reset_om(self):
        self.om = _make_om()

    def test_pilot_live_token_never_inserted_or_flagged(self, monkeypatch, caplog):
        """End-to-end through the REAL _wallet_held_positions(db) -- a wallet
        holding that is entirely a pilot live token never reaches case 1-4
        of reconcile_wallet_to_db's own orphan-recovery logic at all."""
        import logging
        from src.execution import order_manager as om_mod

        token = "tok-pilot-live"
        monkeypatch.setenv("POLYMARKET_DEPOSIT_WALLET", "0xwallet")
        db = MagicMock()
        db.get_open_positions.return_value = []
        db.fav_pilot_live_token_ids.return_value = {token}
        wallet_rows = [{"token_id": token, "redeemable": False, "current_size": 5.88, "avg_price": 0.85}]

        with patch.object(om_mod, "_fetch_wallet_positions_raw", return_value=wallet_rows), \
             caplog.at_level(logging.WARNING, logger="src.execution.order_manager"):
            self.om.reconcile_wallet_to_db(db=db)

        db.insert_trade.assert_not_called()
        db.open_position.assert_not_called()
        orphan_warnings = [r for r in caplog.records if "no JSONL history" in r.getMessage()]
        assert orphan_warnings == []


class TestLoadOpenPositionsExcludesPilotTokens:
    """_load_open_no_positions / _load_open_all_positions (feeding
    check_take_profit_exits and position_tracker.py's snapshot/stop-loss/
    forced-exit logic) never return a mode='live' pilot token_id, even if
    it somehow had an open_positions row (defense-in-depth -- pilot never
    writes open_positions in practice, issue #1554)."""

    def test_load_open_no_positions_excludes_pilot_token(self):
        from src.execution.order_manager import _load_open_no_positions
        db = MagicMock()
        db.get_open_positions.return_value = [
            {"token_id": "tok-pilot", "no_token_id": "tok-pilot", "side": "NO"},
            {"token_id": "tok-real", "no_token_id": "tok-real", "side": "NO"},
        ]
        db.fav_pilot_live_token_ids.return_value = {"tok-pilot"}
        rows = _load_open_no_positions("2026-12-05", db=db)
        assert [r["token_id"] for r in rows] == ["tok-real"]

    def test_load_open_all_positions_excludes_pilot_token(self):
        from src.execution.order_manager import _load_open_all_positions
        db = MagicMock()
        db.get_open_positions.return_value = [
            {"token_id": "tok-pilot", "no_token_id": "tok-pilot", "side": "YES"},
            {"token_id": "tok-real", "no_token_id": "tok-real", "side": "NO"},
        ]
        db.fav_pilot_live_token_ids.return_value = {"tok-pilot"}
        rows = _load_open_all_positions("2026-12-05", db=db)
        assert [r["token_id"] for r in rows] == ["tok-real"]

    def test_check_take_profit_exits_never_sells_a_pilot_position(self):
        """End-to-end: a pilot live token with an (artificial) open_positions
        row is never sold by check_take_profit_exits."""
        om = _make_om()
        db = MagicMock()
        db.get_open_positions.return_value = [{
            "token_id": "tok-pilot", "no_token_id": "tok-pilot", "side": "NO",
            "predicted_price": 90, "station": "KORD", "price_cents": 85,
            "size_eur": 5.0, "bracket_low": 80.0, "bracket_high": 82.0,
            "question": "", "ticker": "T-1",
        }]
        db.fav_pilot_live_token_ids.return_value = {"tok-pilot"}
        live_trader = MagicMock()
        om.check_take_profit_exits(live_trader, "2026-12-05T12:00:00+00:00", db=db)
        live_trader.sell_position.assert_not_called()
