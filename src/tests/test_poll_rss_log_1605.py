"""Tests for the per-poll RSS/uptime log line (issue #1605).

This is the measurement that proves or disproves the httpx-client-reuse fix
-- it must be cheap, emitted once per poll (via _finalize_poll(), which runs
on every path that genuinely polled), and never raise even if /proc is
unreadable (e.g. non-Linux dev machines, sandboxed containers).
"""
import logging
from unittest.mock import MagicMock, patch

from src.scripts.run import _log_rss_and_uptime


_PROC_STATUS_SAMPLE = (
    "Name:\tpython3\n"
    "State:\tS (sleeping)\n"
    "VmPeak:\t  123456 kB\n"
    "VmRSS:\t   81920 kB\n"
    "VmData:\t   99999 kB\n"
)


class TestLogRssAndUptime:
    def test_logs_rss_in_mb_and_uptime(self, caplog):
        with patch("builtins.open", _fake_open(_PROC_STATUS_SAMPLE)):
            with caplog.at_level(logging.INFO, logger="src.scripts.run"):
                _log_rss_and_uptime()

        rss_lines = [r for r in caplog.records if "RSS=" in r.getMessage()]
        assert len(rss_lines) == 1
        msg = rss_lines[0].getMessage()
        assert "RSS=80.0MB" in msg  # 81920 kB / 1024 = 80.0 MB
        assert "uptime=" in msg

    def test_missing_vmrss_line_logs_nothing(self, caplog):
        with patch("builtins.open", _fake_open("Name:\tpython3\nState:\tS\n")):
            with caplog.at_level(logging.INFO, logger="src.scripts.run"):
                _log_rss_and_uptime()

        assert not [r for r in caplog.records if "RSS=" in r.getMessage()]

    def test_unreadable_proc_file_never_raises(self, caplog):
        """/proc/self/status missing or unreadable (non-Linux dev box,
        sandboxed container) must be swallowed silently."""
        def _raise_open(*args, **kwargs):
            raise FileNotFoundError("/proc/self/status")

        with patch("builtins.open", side_effect=_raise_open):
            with caplog.at_level(logging.INFO, logger="src.scripts.run"):
                _log_rss_and_uptime()  # must not raise

        assert not [r for r in caplog.records if "RSS=" in r.getMessage()]

    def test_malformed_vmrss_value_never_raises(self, caplog):
        with patch("builtins.open", _fake_open("VmRSS:\tnot-a-number kB\n")):
            with caplog.at_level(logging.INFO, logger="src.scripts.run"):
                _log_rss_and_uptime()  # must not raise

        assert not [r for r in caplog.records if "RSS=" in r.getMessage()]


def _fake_open(content: str):
    """Build a drop-in for builtins.open() that serves *content* as a
    readable, iterable text file via a context manager, like the real
    /proc/self/status file object _log_rss_and_uptime() reads."""
    def _opener(*args, **kwargs):
        mock_file = MagicMock()
        mock_file.__enter__.return_value = iter(content.splitlines(keepends=True))
        mock_file.__exit__.return_value = False
        return mock_file
    return _opener


class TestFinalizePollCallsRssLogOnce:
    def test_weather_outage_path_logs_rss_once(self):
        """Reuses the TestPollOnceWeatherOutage setup (test_run_wiring.py):
        _finalize_poll() runs on this path too, and must call
        _log_rss_and_uptime() exactly once."""
        import src.monitoring.dashboard as _dash

        def _fake_build_weather(db=None, health_out=None, metars_cache=None):
            return {}

        with (
            patch("src.scripts.run._build_weather", side_effect=_fake_build_weather),
            patch("src.scripts.run._log_open_position_snapshots", return_value=[]),
            patch("src.scripts.run._check_stop_loss_exits"),
            patch("src.scripts.run._load_trades", return_value=[]),
            patch("src.scripts.run._compute_win_rate", return_value=1.0),
            patch("src.scripts.run._log_rss_and_uptime") as mock_rss_log,
        ):
            import src.scripts.run as run_module
            with (
                patch.object(run_module.order_manager, "reconcile_timeout_fills"),
                patch.object(run_module.order_manager, "sync_open_orders"),
                patch.object(run_module.order_manager, "check_take_profit_exits"),
                patch("src.scripts.run.get_weather_markets"),
                patch.object(_dash, "last_poll_ts", None, create=True),
                patch.object(_dash, "weather_health", None, create=True),
            ):
                from src.scripts.run import poll_once
                from src.risk.manager import RiskManager

                mock_risk = MagicMock(spec=RiskManager)
                poll_once(mock_risk, live_trader=None, alert_manager=None, db=None)

        mock_rss_log.assert_called_once()
