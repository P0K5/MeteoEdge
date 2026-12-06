"""Static structural checks for the dashboard Pilot tab (issue #1557).

Same spirit as test_dashboard_tab_bar_scroll_js_logic.py / test_dashboard_
responsive_layer_816.py -- regex assertions against the committed
index.html rather than a full JS execution harness, since this repo has no
browser-automation test infra. Full behavioural verification is done via
browser screenshots in the PR (see the issue's acceptance criteria).
"""
from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
INDEX_HTML = REPO_ROOT / "src" / "dashboard" / "static" / "index.html"


def _html() -> str:
    return INDEX_HTML.read_text(encoding="utf-8")


class TestPilotTabMarkup:

    def test_tab_bar_has_pilot_button(self):
        html = _html()
        assert re.search(r"<button[^>]*onclick=\"switchTab\('pilot'\)\"[^>]*>Pilot</button>", html)

    def test_tab_panel_exists(self):
        html = _html()
        assert '<section id="tab-pilot" class="tab-panel">' in html

    def test_status_header_elements_present(self):
        html = _html()
        for el_id in (
            "pilot-mode-badge", "btn-stop-pilot", "pilot-kill-banner",
            "pilot-stop-error", "pilot-never-run", "pilot-body",
        ):
            assert f'id="{el_id}"' in html, f"missing #{el_id}"

    def test_kill_banner_is_role_alert(self):
        html = _html()
        match = re.search(r'<div class="pilot-kill-banner"[^>]*>', html)
        assert match, "pilot-kill-banner element not found"
        assert 'role="alert"' in match.group(0)

    def test_kpi_row_and_history_elements_present(self):
        html = _html()
        for el_id in ("pilot-kpi-row", "pilot-history-link", "pilot-history-toggle", "pilot-history-row"):
            assert f'id="{el_id}"' in html, f"missing #{el_id}"

    def test_chart_wrap_present(self):
        assert 'id="pilot-chart-wrap"' in _html()

    def test_three_tables_present_with_correct_column_counts(self):
        html = _html()
        assert 'id="pilot-decisions-body"' in html
        assert 'id="pilot-open-body"' in html
        assert 'id="pilot-settled-body"' in html
        # Decided at | Station | Market/bracket | Side | Quoted ask |
        # Decision | Reason | Fill | Slippage | Status = 10 columns
        decisions_section = html[html.index('id="pilot-decisions-body"') - 2000:html.index('id="pilot-decisions-body"')]
        assert decisions_section.count('<th scope="col">') == 10


class TestPilotTabCssClasses:

    def test_new_classes_defined(self):
        html = _html()
        for cls in (
            ".pilot-mode-badge", ".pilot-mode-live", ".pilot-mode-paper", ".pilot-mode-off",
            ".pilot-kill-banner", ".pilot-kpi-tile", ".pilot-decision-entered",
            ".pilot-decision-skipped", ".pilot-bar-fill",
        ):
            assert cls in html, f"missing CSS class {cls}"

    def test_reuses_existing_result_lost_class_not_a_new_one(self):
        """design spec allows a new .pilot-result-lost only if no generic
        'lost' class exists -- .result-lost already does, so the frontend
        JS must reuse it, not invent a duplicate."""
        html = _html()
        assert "result-lost" in html
        assert "result-badge result-lost" in html

    def test_kpi_row_orphan_rule_scoped_not_global(self):
        """The 7-tile orphan-span rule must be scoped to .pilot-kpi-row, never
        rewriting the shared .prob-row 5-tile rule used elsewhere."""
        html = _html()
        assert ".prob-row>.prob-item:last-child:nth-child(5n)" in html, (
            "the original 5-tile orphan rule must remain untouched"
        )
        assert ".pilot-kpi-row>.prob-item:last-child:nth-child(7n)" in html


class TestPilotTabJsWiring:

    def test_switch_tab_lazy_loads_and_polls_pilot(self):
        html = _html()
        assert "if (tab === 'pilot')" in html
        assert "pilotIntervalId = setInterval(loadPilotTab, 30_000)" in html
        assert "if (currentTab === 'pilot' && tab !== 'pilot')" in html

    def test_endpoints_referenced(self):
        html = _html()
        assert "/api/pilot/summary" in html
        assert "/api/pilot/decisions" in html
        assert "/api/pilot/equity" in html

    def test_stop_pilot_reuses_patch_config_helper(self):
        """Per the design spec's Open Question #5, Stop pilot must reuse
        the existing single-key PATCH /api/config plumbing rather than a
        bespoke endpoint."""
        html = _html()
        match = re.search(r"async function stopPilot\(\)\s*\{.*?\n\}", html, re.S)
        assert match, "stopPilot() function not found"
        assert "_patchConfig('FAV_PILOT_MODE', 'off')" in match.group(0)

    def test_stop_pilot_button_has_no_confirm_dialog(self):
        """Per the issue's amendment: Stop pilot is one click, no
        confirmation (overrides the original spec draft's confirm step)."""
        html = _html()
        match = re.search(r"async function stopPilot\(\)\s*\{.*?\n\}", html, re.S)
        assert match
        assert "confirm(" not in match.group(0)

    def test_pilot_functions_defined(self):
        html = _html()
        for fn in (
            "fetchPilotSummary", "renderPilotSummary", "fetchPilotDecisions",
            "fetchPilotOpenPositions", "fetchPilotSettled", "loadPilotEquity",
            "loadPilotTab", "stopPilot", "togglePilotHistory", "gotoPilotConfig",
        ):
            assert f"function {fn}(" in html, f"missing function {fn}"

    def test_goto_pilot_config_clicks_real_config_tab_button(self):
        """Must drive the real #tab-btn-config button (so switchTab's own
        event.target highlighting stays correct) rather than calling
        switchTab() directly from an unrelated element."""
        html = _html()
        match = re.search(r"function gotoPilotConfig\(event\)\s*\{.*?\n\}", html, re.S)
        assert match
        assert "getElementById('tab-btn-config')" in match.group(0)

    def test_fill_rate_and_slippage_na_copy_for_paper(self):
        html = _html()
        assert "N/A — paper fills are simulated at the quoted ask" in html
