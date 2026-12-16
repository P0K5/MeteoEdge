"""Tests for H6-W stake-weighted variant (issue #1589, implementing #1545
amendment H6-W: "stake-weighted variant of H4-R and H5").

Covers:
- h6w_weight() and H6W_STAKE_WEIGHTS constant -- band mapping
- clustered_bootstrap() with optional per-row weights
- h6w_verdict() decision logic and tail diagnostics
- worst_station_day_loss_per_stake() diagnostic function
- evaluate_h4r_h5() returning h6w_h4r and h6w_h5 results
"""
from __future__ import annotations

import json
import pytest

from src.scripts.favourite_rule_eval import (
    H4R_H5_CHECKPOINT_N,
    H4R_H5_FINAL_N,
    H4R_H5_FIRST_READ_N,
    H6W_STAKE_WEIGHTS,
    clustered_bootstrap,
    evaluate_h4r_h5,
    h6w_verdict,
    h6w_weight,
    worst_station_day_loss_per_stake,
)


class TestH6WWeight:
    """Test h6w_weight() function and H6W_STAKE_WEIGHTS constant."""

    def test_weights_map_per_bands(self):
        """Weights map exactly per H6-W amendment: 80–84→0.5, 85–89→1.0, 90–94→1.5, 95–97→2.0."""
        assert h6w_weight(80) == 0.5
        assert h6w_weight(84) == 0.5
        assert h6w_weight(85) == 1.0
        assert h6w_weight(89) == 1.0
        assert h6w_weight(90) == 1.5
        assert h6w_weight(94) == 1.5
        assert h6w_weight(95) == 2.0
        assert h6w_weight(97) == 2.0

    def test_band_edges_exact(self):
        """Band edges (84/85, 89/90, 94/95) are exact boundaries."""
        assert h6w_weight(84) == 0.5 and h6w_weight(85) == 1.0
        assert h6w_weight(89) == 1.0 and h6w_weight(90) == 1.5
        assert h6w_weight(94) == 1.5 and h6w_weight(95) == 2.0

    def test_outside_band_raises_error(self):
        """ask_cents outside [80, 97] raises ValueError."""
        with pytest.raises(ValueError):
            h6w_weight(79)
        with pytest.raises(ValueError):
            h6w_weight(98)
        with pytest.raises(ValueError):
            h6w_weight(50)

    def test_constant_values(self):
        """H6W_STAKE_WEIGHTS constant matches amendment specification."""
        assert H6W_STAKE_WEIGHTS == (
            (80, 84, 0.5), (85, 89, 1.0), (90, 94, 1.5), (95, 97, 2.0)
        )


class TestWeightedBootstrap:
    """Test clustered_bootstrap() with optional per-row weights parameter."""

    def test_unweighted_behavior_unchanged(self):
        """With row_weights=None, results match original unweighted behavior."""
        rows = [
            {"roi": 0.05, "cluster_key": ("KORD", "2026-12-14")},
            {"roi": -0.02, "cluster_key": ("KORD", "2026-12-14")},
            {"roi": 0.03, "cluster_key": ("KSEA", "2026-12-14")},
        ]
        boot = clustered_bootstrap(rows, n_resamples=1000, seed=1545, row_weights=None)
        assert boot["n"] == 3
        expected_mean = (0.05 - 0.02 + 0.03) / 3
        assert boot["mean_roi"] == pytest.approx(expected_mean, abs=1e-6)

    def test_uniform_weights_equals_unweighted(self):
        """With all weights = 1.0, weighted bootstrap == unweighted (same seed)."""
        rows = [
            {"roi": 0.05, "cluster_key": ("KORD", "2026-12-14")},
            {"roi": -0.02, "cluster_key": ("KORD", "2026-12-14")},
            {"roi": 0.03, "cluster_key": ("KSEA", "2026-12-14")},
        ]

        def uniform_weight(r):
            return 1.0

        boot_weighted = clustered_bootstrap(
            rows, n_resamples=1000, seed=1545, row_weights=uniform_weight
        )
        boot_unweighted = clustered_bootstrap(
            rows, n_resamples=1000, seed=1545, row_weights=None
        )

        # Both must have identical results (same seed, same clustering)
        assert boot_weighted["n"] == boot_unweighted["n"]
        assert boot_weighted["mean_roi"] == pytest.approx(boot_unweighted["mean_roi"], abs=1e-6)
        assert boot_weighted["p5"] == pytest.approx(boot_unweighted["p5"], abs=1e-6)

    def test_hand_computable_weighted_case(self):
        """Two rows in different bands: weighted mean = Σ(w·roi) / Σw."""
        # Row 1: 85 cents (weight 1.0), ROI +0.10
        # Row 2: 90 cents (weight 1.5), ROI +0.06
        # Weighted mean = (1.0*0.10 + 1.5*0.06) / (1.0 + 1.5) = 0.19 / 2.5 = 0.076
        rows = [
            {"roi": 0.10, "ask_cents": 85, "cluster_key": ("KORD", "2026-12-14")},
            {"roi": 0.06, "ask_cents": 90, "cluster_key": ("KSEA", "2026-12-14")},
        ]
        boot = clustered_bootstrap(rows, n_resamples=100, seed=1545, row_weights=h6w_weight)
        expected_mean = (1.0 * 0.10 + 1.5 * 0.06) / (1.0 + 1.5)
        assert boot["mean_roi"] == pytest.approx(expected_mean, abs=1e-6)


class TestH6WVerdict:
    """Test h6w_verdict() decision logic per H6-W amendment."""

    def test_under_400_is_collecting(self):
        """Below H4R_H5_FIRST_READ_N (400), status is 'collecting'."""
        rows = [
            {
                "roi": 0.05,
                "ts": "2026-12-14T20:00:00+00:00",
                "ask_cents": 85,
                "cluster_key": ("KORD", "2026-12-14"),
            },
            {
                "roi": 0.03,
                "ts": "2026-12-14T21:00:00+00:00",
                "ask_cents": 90,
                "cluster_key": ("KSEA", "2026-12-14"),
            },
        ]
        result = h6w_verdict(rows, parent_status="ELIGIBLE", n_resamples=100)
        assert result["status"] == "collecting"
        assert result["n"] == 2
        assert result["boot"] is None

    def test_400_to_999_descriptive(self):
        """At 400–999, status is 'first read (descriptive)'."""
        rows = []
        for i in range(400):
            rows.append(
                {
                    "roi": 0.01,
                    "ts": f"2026-12-14T{20 + (i // 60):02d}:{i % 60:02d}:00+00:00",
                    "ask_cents": 85,
                    "cluster_key": ("KORD", "2026-12-14"),
                }
            )
        result = h6w_verdict(rows, parent_status="ELIGIBLE", n_resamples=100)
        assert result["status"] == "first read (descriptive)"
        assert result["n"] == 400
        assert result["boot"] is not None
        assert result["boot"]["mean_roi"] is not None

    def test_parent_drop_forces_h6w_drop(self):
        """If parent is DROP, H6-W is DROP regardless of weighted mean."""
        rows = []
        for i in range(1000):
            rows.append(
                {
                    "roi": 0.05,
                    "ts": f"2026-12-14T{20 + (i // 60):02d}:{i % 60:02d}:00+00:00",
                    "ask_cents": 85,
                    "cluster_key": ("KORD", f"2026-12-{14 + i // 500}"),
                }
            )
        result = h6w_verdict(rows, parent_status="DROP", n_resamples=100)
        assert result["status"] == "DROP"


class TestWorstStationDayLoss:
    """Test worst_station_day_loss_per_stake() diagnostic."""

    def test_unweighted_loss(self):
        """Worst loss per $1 stake (unweighted)."""
        rows = [
            {"roi": -0.30, "cluster_key": ("KORD", "2026-12-14")},
            {"roi": 0.05, "cluster_key": ("KORD", "2026-12-14")},
            {"roi": -0.10, "cluster_key": ("KSEA", "2026-12-15")},
        ]
        worst = worst_station_day_loss_per_stake(rows, row_weight_fn=None)
        # KORD 2026-12-14: (-0.30 + 0.05) / 2 = -0.125 per $1 stake
        # KSEA 2026-12-15: -0.10 / 1 = -0.10 per $1 stake
        # Worst is -0.125
        assert worst == pytest.approx(-0.125, abs=1e-6)

    def test_weighted_loss(self):
        """Worst loss per $1 stake (weighted with h6w_weight)."""
        rows = [
            {"roi": -0.30, "ask_cents": 85, "cluster_key": ("KORD", "2026-12-14")},
            {"roi": 0.05, "ask_cents": 90, "cluster_key": ("KORD", "2026-12-14")},
            {"roi": -0.10, "ask_cents": 80, "cluster_key": ("KSEA", "2026-12-15")},
        ]
        worst = worst_station_day_loss_per_stake(rows, row_weight_fn=h6w_weight)
        # KORD 2026-12-14: (1.0*(-0.30) + 1.5*0.05) / (1.0 + 1.5) = -0.09 per $1
        # KSEA 2026-12-15: (0.5*(-0.10)) / 0.5 = -0.10 per $1
        # Worst is -0.10
        assert worst == pytest.approx(-0.10, abs=1e-6)

    def test_empty_rows_returns_none(self):
        """Empty rows list returns None."""
        worst = worst_station_day_loss_per_stake([], row_weight_fn=None)
        assert worst is None


class TestEvaluateH4RH5ReturnsH6W:
    """Test evaluate_h4r_h5() returns h6w_h4r and h6w_h5 keys."""

    def test_h6w_keys_present_in_result(self, tmp_path, monkeypatch):
        """evaluate_h4r_h5() returns h6w_h4r and h6w_h5 alongside flat parents."""
        base = tmp_path / "snapshots.jsonl"
        rows = [
            {
                "ts": "2026-12-14T20:09:07+00:00",
                "direction": "high",
                "ticker": "A",
                "station": "KORD",
                "date": "2026-12-14",
                "yes_ask": 15,
                "no_ask": 85,
                "no_book_status": "ok",
                "no_ask_levels": [{"price": 0.85, "size": 5}],
                "minutes_to_settlement": 500,
            },
        ]
        base.write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
        )
        monkeypatch.setattr(
            "src.scripts.favourite_rule_eval.load_outcomes",
            lambda tickers, db_path=None, gamma_cache_path=None: {"A": False},
        )
        result = evaluate_h4r_h5(snapshot_base=base, n_resamples=100)
        assert "h6w_h4r" in result
        assert "h6w_h5" in result
        assert isinstance(result["h6w_h4r"], dict)
        assert isinstance(result["h6w_h5"], dict)
        assert "status" in result["h6w_h4r"]
        assert "status" in result["h6w_h5"]
