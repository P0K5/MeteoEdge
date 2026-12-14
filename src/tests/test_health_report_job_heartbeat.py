"""Tests for the Scheduled Jobs heartbeat section (issue #1422).
systemctl is mocked; no real systemd needed."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from src.scripts import daily_health_report as dhr

NOW = datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc)
JOBS = list(dhr.SCHEDULED_JOB_INTERVALS_S)


def _timer(active="active", last="Wed 2026-10-14 11:50:00 UTC", load="loaded"):
    return f"LoadState={load}\nActiveState={active}\nLastTriggerUSec={last}\n"


def _svc(result="success", status="0"):
    return f"Result={result}\nExecMainStatus={status}\n"


def _run(timers=None, svcs=None):
    timers, svcs = timers or {}, svcs or {}

    def fake(*args):
        unit = args[1]
        job, kind = unit.rsplit(".", 1)
        if kind == "timer":
            return timers.get(job, _timer())
        return svcs.get(job, _svc())
    with patch.object(dhr, "_systemctl", side_effect=fake):
        return dhr._build_job_heartbeat(None, NOW)


def test_healthy():
    lines, flags = _run()
    assert flags == {"status": "OK", "details": []}
    assert not any("[" in ln for ln in lines)


def test_overdue():
    old = _timer(last="Mon 2026-10-12 11:50:00 UTC")  # just past the 48h (2x24h) threshold
    _lines, flags = _run(timers={"meteoedge-settle": old})
    assert flags["status"] == "WARN"
    assert "meteoedge-settle overdue" in flags["details"][0]


def test_daily_job_within_two_intervals_ok():
    t = _timer(last="Tue 2026-10-13 06:00:00 UTC")  # 30h ago
    _lines, flags = _run(timers={"meteoedge-settle": t})
    assert flags["status"] == "OK"


def test_failed():
    lines, flags = _run(svcs={"meteoedge-settle": _svc("exit-code", "1")})
    assert flags["status"] == "WARN"
    assert any("[FAILED]" in ln for ln in lines)


def test_timer_inactive():
    lines, flags = _run(timers={"meteoedge-settle": _timer(active="inactive")})
    assert flags["status"] == "WARN"
    assert any("[INACTIVE]" in ln for ln in lines)


def test_not_installed_does_not_warn():
    missing = _timer(load="not-found", active="inactive", last="")
    lines, flags = _run(timers={"meteoedge-settle": missing})
    assert flags["status"] == "OK"
    assert any("not installed" in ln for ln in lines)


def test_never_run_warns():
    """Issue #1581: an installed, active timer that has never fired is now
    a WARN -- every job in SCHEDULED_JOB_INTERVALS_S is a long-established
    production timer, so "never run" is itself the anomaly, unlike "not
    installed on this host" above (which legitimately happens on a dev
    box and must stay quiet)."""
    fresh = _timer(last="n/a")
    lines, flags = _run(timers={"meteoedge-settle": fresh})
    assert flags["status"] == "WARN"
    assert any("never run" in ln for ln in lines)
    assert any("[NEVER RUN]" in ln for ln in lines)
    assert "meteoedge-settle never run" in flags["details"]


def test_systemctl_unavailable():
    with patch.object(dhr, "_systemctl", side_effect=FileNotFoundError):
        lines, flags = dhr._build_job_heartbeat(None, NOW)
    assert flags["status"] == "UNKNOWN"
    assert any("unavailable" in ln for ln in lines)


def test_verdict_hook():
    sections = [("job_heartbeat", [], {"status": "WARN", "details": ["x overdue"]})]
    assert "x overdue" in dhr._build_verdict(sections)[2]


def _interval_from_timer(text: str) -> int:
    """Mirrors SCHEDULED_JOB_INTERVALS_S's own derivation rule (issue #1581):
    a single ``*:MM/NN`` OnCalendar -> NN minutes; one or more daily
    ``OnCalendar`` entries -> ``24h / (number of entries)`` (assumes roughly
    even spacing -- true for every job here, see the dict's own comment);
    no OnCalendar at all -> ``OnUnitActiveSec=<N>min`` directly."""
    cal = re.findall(r"^OnCalendar=(.+)$", text, re.M)
    if not cal:
        m = re.search(r"^OnUnitActiveSec=(\d+)min$", text, re.M)
        assert m, f"expected OnCalendar or OnUnitActiveSec in timer file: {text!r}"
        return int(m.group(1)) * 60
    if len(cal) == 1:
        m = re.fullmatch(r"\*:(\d+)/(\d+)", cal[0].strip())
        if m:
            return int(m.group(2)) * 60
    for c in cal:
        assert re.fullmatch(r"\*-\*-\* \d\d:\d\d:\d\d UTC", c.strip()), c
    return (24 * 3600) // len(cal)


@pytest.mark.parametrize("job", JOBS)
def test_interval_table_matches_timer_files(job):
    path = dhr._SYSTEMD_DIR / f"{job}.timer"
    assert path.exists()
    assert dhr.SCHEDULED_JOB_INTERVALS_S[job] == _interval_from_timer(path.read_text())
