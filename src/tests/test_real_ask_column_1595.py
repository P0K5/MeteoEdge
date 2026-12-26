"""Tests for trades.real_ask_cents / trades.entry_book_status (issue #1595).

Covers:
- Fresh DB has both columns on trades, NULL by default
- Migration adds both columns idempotently to a pre-existing DB missing them
- insert_trade() (the live path) accepts and persists both columns
- upsert_shadow_trade() accepts and persists both columns on insert, AND
  refreshes them on the dedup-hit UPDATE path -- the SAME refresh rule
  actual_price already follows (unlike is_next_day/market_date, which are
  insert-only)
- actual_price and pnl are completely unaffected by either new column

Purely additive: no test here changes actual_price, pnl, or
settle_shadow_trades() semantics.
"""
from src.data.db import Database


def _fresh_db() -> Database:
    return Database(":memory:")


def _col_names(db: Database, table: str) -> set[str]:
    rows = db._conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row[1] for row in rows}


class TestFreshInstallHasColumns:
    def test_trades_has_real_ask_cents(self):
        db = _fresh_db()
        assert "real_ask_cents" in _col_names(db, "trades")

    def test_trades_has_entry_book_status(self):
        db = _fresh_db()
        assert "entry_book_status" in _col_names(db, "trades")


class TestMigrationUpgradesOldDb:
    def _legacy_db(self) -> Database:
        """Simulate a pre-#1595 DB missing both columns.

        Recreates the real DDL (minus the two new columns) rather than using
        "CREATE TABLE ... AS SELECT" -- that construct drops CHECK
        constraints, which would make the unrelated trades.mode CHECK
        migration misfire (same rationale as test_next_day_column.py's
        TestTradesIsNextDayMigration._legacy_db / test_market_date_column.py's
        TestMarketDateMigrationTrades._legacy_db).
        """
        db = _fresh_db()
        db._conn.execute("PRAGMA foreign_keys=OFF")
        db._conn.executescript(
            """
            DROP TABLE trades;
            CREATE TABLE trades (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                ts              TEXT NOT NULL,
                station         TEXT NOT NULL,
                ticker          TEXT NOT NULL,
                bracket_low     REAL NOT NULL,
                bracket_high    REAL NOT NULL,
                side            TEXT NOT NULL CHECK(side IN ('YES','NO')),
                predicted_price INTEGER NOT NULL,
                actual_price    INTEGER NOT NULL,
                slippage        INTEGER,
                predicted_edge  REAL NOT NULL,
                mode            TEXT NOT NULL CHECK(mode IN ('paper','live','shadow')),
                order_id        TEXT,
                outcome         TEXT,
                pnl             REAL,
                capital_before  REAL NOT NULL,
                capital_after   REAL,
                settled_at      TEXT,
                direction       TEXT NOT NULL DEFAULT 'high',
                is_next_day     INTEGER NOT NULL DEFAULT 0,
                market_date     TEXT
            );
            """
        )
        db._conn.execute("PRAGMA foreign_keys=ON")
        db._conn.commit()
        return db

    def test_migration_adds_both_columns(self):
        db = self._legacy_db()
        assert "real_ask_cents" not in _col_names(db, "trades")
        assert "entry_book_status" not in _col_names(db, "trades")
        db._migrate()
        assert "real_ask_cents" in _col_names(db, "trades")
        assert "entry_book_status" in _col_names(db, "trades")

    def test_migration_is_idempotent(self):
        db = _fresh_db()
        db._migrate()
        db._migrate()
        assert "real_ask_cents" in _col_names(db, "trades")
        assert "entry_book_status" in _col_names(db, "trades")

    def test_existing_rows_default_to_null(self):
        db = self._legacy_db()
        db._conn.execute(
            "INSERT INTO trades (ts, station, ticker, bracket_low, bracket_high, side, "
            "predicted_price, actual_price, predicted_edge, mode, capital_before) "
            "VALUES ('2026-11-01T00:00:00Z', 'KORD', 'OLD-1', 81.0, 83.0, 'YES', "
            "50, 55, 10.0, 'live', 5.0)"
        )
        db._conn.commit()
        db._migrate()
        row = db._conn.execute(
            "SELECT real_ask_cents, entry_book_status FROM trades WHERE ticker='OLD-1'"
        ).fetchone()
        assert row[0] is None
        assert row[1] is None


class TestInsertTradeLivePath:
    def test_defaults_to_null(self):
        db = _fresh_db()
        db.insert_trade(
            ts="2026-12-01T00:00:00Z", station="KORD", ticker="LIVE-RA-1",
            bracket_low=81.0, bracket_high=83.0, side="NO",
            predicted_price=20, actual_price=78, predicted_edge=15.0,
            mode="live", capital_before=5.0,
        )
        row = db._conn.execute(
            "SELECT real_ask_cents, entry_book_status FROM trades WHERE ticker='LIVE-RA-1'"
        ).fetchone()
        assert row[0] is None
        assert row[1] is None

    def test_persists_real_ask_fields(self):
        db = _fresh_db()
        db.insert_trade(
            ts="2026-12-01T00:00:00Z", station="KORD", ticker="LIVE-RA-2",
            bracket_low=81.0, bracket_high=83.0, side="NO",
            predicted_price=20, actual_price=78, predicted_edge=15.0,
            mode="live", capital_before=5.0,
            real_ask_cents=83.7, entry_book_status="ok",
        )
        row = db._conn.execute(
            "SELECT real_ask_cents, entry_book_status, actual_price FROM trades WHERE ticker='LIVE-RA-2'"
        ).fetchone()
        assert row[0] == 83.7
        assert row[1] == "ok"
        assert row[2] == 78  # actual_price (fill price) is untouched


class TestUpsertShadowTradeRealAsk:
    def _upsert(self, db, ticker, **kw):
        defaults = dict(
            ts="2026-12-01T00:00:00Z", station="KORD", ticker=ticker,
            bracket_low=81.0, bracket_high=83.0, side="NO",
            predicted_price=5, actual_price=78, predicted_edge=15.0,
        )
        defaults.update(kw)
        return db.upsert_shadow_trade(**defaults)

    def test_defaults_to_null(self):
        db = _fresh_db()
        self._upsert(db, "SHADOW-RA-1")
        row = db._conn.execute(
            "SELECT real_ask_cents, entry_book_status FROM trades WHERE ticker='SHADOW-RA-1'"
        ).fetchone()
        assert row[0] is None
        assert row[1] is None

    def test_persists_on_insert(self):
        db = _fresh_db()
        self._upsert(db, "SHADOW-RA-2", real_ask_cents=81.2, entry_book_status="ok")
        row = db._conn.execute(
            "SELECT real_ask_cents, entry_book_status FROM trades WHERE ticker='SHADOW-RA-2'"
        ).fetchone()
        assert row[0] == 81.2
        assert row[1] == "ok"

    def test_out_of_band_price_still_persists(self):
        """A shadow candidate whose displayed price is outside 75-99c still
        gets its real-ask fields stored -- real_ask_cents is NOT bounded to
        the H4 zone band."""
        db = _fresh_db()
        self._upsert(
            db, "SHADOW-RA-OOB", actual_price=20, real_ask_cents=23.5, entry_book_status="ok",
        )
        row = db._conn.execute(
            "SELECT real_ask_cents, entry_book_status FROM trades WHERE ticker='SHADOW-RA-OOB'"
        ).fetchone()
        assert row[0] == 23.5
        assert row[1] == "ok"

    def test_fetch_failure_persists_null_and_error(self):
        db = _fresh_db()
        self._upsert(db, "SHADOW-RA-ERR", real_ask_cents=None, entry_book_status="error")
        row = db._conn.execute(
            "SELECT real_ask_cents, entry_book_status FROM trades WHERE ticker='SHADOW-RA-ERR'"
        ).fetchone()
        assert row[0] is None
        assert row[1] == "error"

    def test_dedup_hit_refreshes_real_ask_fields_like_actual_price(self):
        """Unlike is_next_day/market_date (insert-only), real_ask_cents and
        entry_book_status follow actual_price's refresh rule: a same-day
        re-poll of an already-logged bracket must overwrite the previous
        values, not keep the first-seen ones."""
        db = _fresh_db()
        row_id1, created1 = self._upsert(
            db, "SHADOW-RA-3", actual_price=78, real_ask_cents=80.1, entry_book_status="ok",
        )
        assert created1 is True
        row_id2, created2 = self._upsert(
            db, "SHADOW-RA-3-again", actual_price=82, real_ask_cents=84.9, entry_book_status="ok",
        )
        assert created2 is False
        assert row_id2 == row_id1
        row = db._conn.execute(
            "SELECT actual_price, real_ask_cents, entry_book_status FROM trades WHERE id=?",
            (row_id1,),
        ).fetchone()
        assert row[0] == 82
        assert row[1] == 84.9
        assert row[2] == "ok"

    def test_dedup_hit_can_refresh_to_error_status(self):
        """A poll whose batched fetch failed must be able to overwrite a
        previous 'ok' with 'error'/NULL -- the latest observation wins,
        same as actual_price."""
        db = _fresh_db()
        row_id1, _ = self._upsert(
            db, "SHADOW-RA-4", real_ask_cents=80.0, entry_book_status="ok",
        )
        row_id2, created2 = self._upsert(
            db, "SHADOW-RA-4-again", real_ask_cents=None, entry_book_status="error",
        )
        assert created2 is False
        assert row_id2 == row_id1
        row = db._conn.execute(
            "SELECT real_ask_cents, entry_book_status FROM trades WHERE id=?", (row_id1,),
        ).fetchone()
        assert row[0] is None
        assert row[1] == "error"


class TestActualPriceAndPnlUnaffected:
    def test_actual_price_byte_identical_regardless_of_real_ask_args(self):
        """actual_price must be identical whether or not real_ask_cents/
        entry_book_status are passed -- the new columns are purely additive."""
        db_without = _fresh_db()
        db_without.upsert_shadow_trade(
            ts="2026-12-01T00:00:00Z", station="KORD", ticker="CMP-1",
            bracket_low=81.0, bracket_high=83.0, side="NO",
            predicted_price=5, actual_price=78, predicted_edge=15.0,
        )
        db_with = _fresh_db()
        db_with.upsert_shadow_trade(
            ts="2026-12-01T00:00:00Z", station="KORD", ticker="CMP-1",
            bracket_low=81.0, bracket_high=83.0, side="NO",
            predicted_price=5, actual_price=78, predicted_edge=15.0,
            real_ask_cents=83.4, entry_book_status="ok",
        )
        row_without = db_without._conn.execute(
            "SELECT actual_price FROM trades WHERE ticker='CMP-1'"
        ).fetchone()
        row_with = db_with._conn.execute(
            "SELECT actual_price FROM trades WHERE ticker='CMP-1'"
        ).fetchone()
        assert row_without[0] == row_with[0] == 78

    def test_pnl_column_untouched_by_upsert_shadow_trade(self):
        db = _fresh_db()
        row_id, _ = db.upsert_shadow_trade(
            ts="2026-12-01T00:00:00Z", station="KORD", ticker="CMP-2",
            bracket_low=81.0, bracket_high=83.0, side="NO",
            predicted_price=5, actual_price=78, predicted_edge=15.0,
            real_ask_cents=83.4, entry_book_status="ok",
        )
        row = db._conn.execute("SELECT pnl FROM trades WHERE id=?", (row_id,)).fetchone()
        assert row[0] is None
