"""A day without meter values on the gateway is "no data", not a failure.

For a range without values the gateway sends no values table, only "Keine
Zählerdaten vorhanden" (measured on firmware 00931-34864, 2026-11-29). Up to
3.9.3 the nightly fetch reported that as "Meter values table not found in SMGW
response": a parse error, retried every two hours, instead of the notice that
the gateway has no values for the day.
"""

from __future__ import annotations

from datetime import date, time
from pathlib import Path

import pytest

from custom_components.smgw_han.smgw_client import (
    SmgwClient,
    SmgwNoDataError,
    SmgwParseError,
)

FIXTURES = Path(__file__).parent / "fixtures"
ZONES = [(time(0, 0), "Go"), (time(5, 0), "Standard")]
DAY = date(2026, 11, 5)


class _Gateway(SmgwClient):
    """SmgwClient whose daily-fetch requests are answered from memory."""

    def __init__(self, values_page: str) -> None:
        super().__init__("https://gw.invalid/cgi-bin/hanservice.cgi", "u", "p")
        self.values_page = values_page

    async def _login(self) -> str:
        self._token = "tkn"
        return ""

    async def _logout(self) -> None:
        self._token = None

    async def _post(self, data: dict) -> str:
        action = data["action"]
        if action == "meterform":
            return (FIXTURES / "meterform_single.html").read_text(encoding="utf-8")
        if action == "showMeterValuesForm":
            return (
                '<form name="input_metervalues">'
                '<input type="hidden" name="mid" value="values-mid"/></form>'
            )
        if action == "showMeterValues":
            return self.values_page
        raise AssertionError(f"unexpected action {action}")


async def test_a_day_without_values_is_no_data():
    page = (FIXTURES / "showmetervalues_no_data.html").read_text(encoding="utf-8")
    with pytest.raises(SmgwNoDataError):
        await _Gateway(page).async_fetch_daily_data(DAY, ZONES)


async def test_an_unexpected_page_stays_a_parse_error_with_its_text():
    page = '<html><body><div class="content">Interner Fehler</div></body></html>'
    with pytest.raises(SmgwParseError, match="'Interner Fehler'"):
        await _Gateway(page).async_fetch_daily_data(DAY, ZONES)
