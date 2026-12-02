"""Every way the nightly fetch can fail gets a reason the user can act on (3.9.5).

Up to 3.9.4 the fetch notices showed the client's English exception text, and
some of it was misleading: a gateway that answered too slowly at login read
"Timeout connecting", one that dropped the connection read "Cannot connect".
Now the client sorts each failure into a reason together with the step it
happened in, the gateway's HTTP code always goes along, and the coordinator
shows the reason in the reader's language with the technical text below it.
A configured meter that vanished from the gateway gets a notice of its own.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from datetime import date, time, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from ha_testing import MockConfigEntry

from custom_components.smgw_han import async_remove_entry
from custom_components.smgw_han import smgw_client as sc
from custom_components.smgw_han.const import (
    CONF_METER_ID,
    DOMAIN,
    ISSUE_FETCH_FAILED,
    ISSUE_FETCH_RETRYING,
    ISSUE_METER_MISSING,
    ISSUE_METER_MISSING_SEVERAL,
)
from custom_components.smgw_han.coordinator import (
    FetchFailed,
    SmgwCoordinator,
    meter_issue_id,
)
from custom_components.smgw_han.smgw_client import (
    SmgwClient,
    SmgwConnectionError,
    SmgwMeterMissingError,
    SmgwNoDataError,
    SmgwParseError,
)

COMPONENT = Path(__file__).parent.parent / "custom_components" / "smgw_han"
BASE_URL = "https://192.0.2.10/cgi-bin/hanservice.cgi"
DAY = date(2026, 11, 30)
ZONES = [(time(0, 0), "Go"), (time(5, 0), "Standard")]
METER_A = "1abc0000000001"  # synthetic meter numbers
METER_B = "1abc0000000002"

START_PAGE = (
    '<html><body><div class="content">Willkommen</div>'
    '<form><input type="hidden" name="tkn" value="t0"/></form></body></html>'
)
METER_PAGE = (
    '<html><body><form name="meterform">'
    '<input type="hidden" name="tkn" value="t1"/>'
    '<select id="meterform_select_meter" name="mid">'
    f'<option value="mid-1">01005e318002.{METER_A}.sm</option>'
    "</select></form></body></html>"
)
QUERY_FORM = (
    '<html><body><form name="input_metervalues">'
    '<input type="hidden" name="tkn" value="t2"/>'
    '<input type="hidden" name="mid" value="values-mid"/></form></body></html>'
)


@pytest.fixture(autouse=True)
def _enable(enable_custom_integrations):
    yield


# --- The client sorts each failure into a reason ---------------------------


def _client(answers: dict, *, token: str | None = None) -> SmgwClient:
    """A client whose gateway answers from ``answers``.

    Keys are "login" (the GET) and the POST actions; a value is a page, an
    ``httpx.Response`` or an exception class/instance to raise.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            step = "login"
        else:
            form = urllib.parse.parse_qs(request.content.decode())
            step = form["action"][0]
        answer = answers.get(step, START_PAGE if step == "login" else "")
        if isinstance(answer, type) and issubclass(answer, Exception):
            raise answer("synthetic", request=request)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, text=answer)

    client = SmgwClient(BASE_URL, "u", "p")
    client._token = token
    client._client = httpx.AsyncClient(
        timeout=30.0, transport=httpx.MockTransport(handler)
    )
    return client


async def _fetch(answers: dict, meter: str | None = None) -> SmgwClient:
    client = _client(answers)
    await client.async_fetch_daily_data(DAY, ZONES, target_meter_id=meter)
    return client


@pytest.mark.parametrize(
    ("raised", "reason", "placeholders"),
    [
        (httpx.ConnectError, sc.REASON_UNREACHABLE, {"host": "192.0.2.10"}),
        (httpx.ConnectTimeout, sc.REASON_UNREACHABLE, {"host": "192.0.2.10"}),
        (
            httpx.ReadTimeout,
            sc.REASON_NO_ANSWER,
            {"step": sc.STEP_LOGIN, "seconds": "30"},
        ),
        (
            httpx.RemoteProtocolError,
            sc.REASON_CONNECTION_DROPPED,
            {"step": sc.STEP_LOGIN},
        ),
        (httpx.ReadError, sc.REASON_CONNECTION_DROPPED, {"step": sc.STEP_LOGIN}),
        (
            httpx.UnsupportedProtocol,
            sc.REASON_REQUEST_FAILED,
            {"step": sc.STEP_LOGIN},
        ),
        (
            httpx.TooManyRedirects,
            sc.REASON_REQUEST_FAILED,
            {"step": sc.STEP_LOGIN},
        ),
    ],
)
async def test_a_failed_login_request_names_what_went_wrong(
    raised, reason, placeholders
):
    with pytest.raises(SmgwConnectionError) as err:
        await _fetch({"login": raised})
    assert err.value.reason == reason
    assert err.value.placeholders == placeholders
    # The technical text keeps the httpx type: its message may be empty.
    assert raised.__name__ in err.value.detail


async def test_the_http_code_always_goes_along():
    with pytest.raises(SmgwConnectionError) as err:
        await _fetch({"login": httpx.Response(503)})
    assert err.value.reason == sc.REASON_HTTP_ERROR
    assert err.value.placeholders == {
        "step": sc.STEP_LOGIN,
        "status": "503",
        "status_text": "Service Unavailable",
    }

    with pytest.raises(SmgwConnectionError) as err:
        await _fetch(
            {
                "meterform": METER_PAGE,
                "showMeterValuesForm": QUERY_FORM,
                "showMeterValues": httpx.Response(500),
            }
        )
    assert err.value.placeholders == {
        "step": sc.STEP_METER_VALUES,
        "status": "500",
        "status_text": "Internal Server Error",
    }


async def test_a_timeout_names_the_step_and_the_limit():
    with pytest.raises(SmgwConnectionError) as err:
        await _fetch({"meterform": httpx.ReadTimeout})
    assert err.value.reason == sc.REASON_NO_ANSWER
    assert err.value.placeholders == {
        "step": sc.STEP_METER_PAGE,
        "seconds": "30",
    }


async def test_a_start_page_without_session_key_is_quoted():
    page = (
        '<html><body><div class="content">Selbsttest gestartet. Die '
        "Verbindung wird jetzt ungültig.</div></body></html>"
    )
    with pytest.raises(SmgwParseError) as err:
        await _fetch({"login": page})
    assert err.value.reason == sc.REASON_NO_SESSION_KEY
    assert err.value.placeholders == {
        "page": "Selbsttest gestartet. Die Verbindung wird jetzt ungültig."
    }
    # The quote is in the reason already; the details stay short ...
    assert "Selbsttest" not in err.value.detail
    # ... while the log line keeps it.
    assert "Selbsttest" in str(err.value)


async def test_a_long_page_is_cut_for_the_notice():
    page = f'<html><body><div class="content">{"x" * 400}</div></body></html>'
    with pytest.raises(SmgwParseError) as err:
        await _fetch({"login": page})
    quote = err.value.placeholders["page"]
    assert quote == "x" * sc.PAGE_QUOTE_LIMIT + " …"
    assert sc.PAGE_QUOTE_LIMIT == 300  # the self-test page (208) fits whole


async def test_an_empty_page_is_not_quoted_as_nothing():
    with pytest.raises(SmgwParseError) as err:
        await _fetch({"login": "<html><body></body></html>"})
    assert err.value.placeholders == {"page": "—"}


async def test_a_meter_page_without_meter_selection():
    page = '<html><body><div class="content">Wartung</div></body></html>'
    with pytest.raises(SmgwParseError) as err:
        await _fetch({"meterform": page})
    assert err.value.reason == sc.REASON_NO_METER_SELECT
    assert err.value.placeholders == {"page": "Wartung"}


async def test_an_empty_meter_selection():
    page = '<select id="meterform_select_meter" name="mid"></select>'
    with pytest.raises(SmgwParseError) as err:
        await _fetch({"meterform": page})
    assert err.value.reason == sc.REASON_NO_METER
    assert err.value.placeholders == {}


async def test_a_query_form_without_the_meter_handle():
    page = '<html><body><div class="content">Sitzung abgelaufen</div></body></html>'
    with pytest.raises(SmgwParseError) as err:
        await _fetch({"meterform": METER_PAGE, "showMeterValuesForm": page})
    assert err.value.reason == sc.REASON_NO_QUERY_ID
    assert err.value.placeholders == {"page": "Sitzung abgelaufen"}


async def test_a_values_page_without_table():
    page = '<html><body><div class="content">Interner Fehler</div></body></html>'
    with pytest.raises(SmgwParseError) as err:
        await _fetch(
            {
                "meterform": METER_PAGE,
                "showMeterValuesForm": QUERY_FORM,
                "showMeterValues": page,
            }
        )
    assert err.value.reason == sc.REASON_NO_VALUES_TABLE
    assert err.value.placeholders == {"page": "Interner Fehler"}
    assert err.value.detail == "Meter values table not found in SMGW response"


async def test_a_request_without_login_is_reported_as_a_bug():
    client = _client({})
    with pytest.raises(sc.SmgwClientError) as err:
        await client._post({"action": "meterform"})
    await client.close()
    assert err.value.reason == sc.REASON_NOT_LOGGED_IN


async def test_a_vanished_meter_names_both_sides_in_full():
    with pytest.raises(SmgwMeterMissingError) as err:
        await _fetch({"meterform": METER_PAGE}, meter=METER_B)
    assert err.value.configured == METER_B
    assert err.value.available == [METER_A]
    # Still a parse error for the config flow, which only knows that one.
    assert isinstance(err.value, SmgwParseError)


# --- The coordinator shows the reason in the reader's language -------------


class _FetchStub:
    firmware_version = None
    gateway_id = None

    def __init__(self, exc: Exception | None = None, result=None) -> None:
        self._exc = exc
        self._result = result

    async def async_fetch_daily_data(
        self, target_date, zones=None, target_meter_id=None,
        known_registers=frozenset(),
    ):
        if self._exc is not None:
            raise self._exc
        return self._result

    async def close(self):
        pass


def _coordinator(hass: HomeAssistant, exc: Exception | None = None, result=None):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_METER_ID: METER_A})
    entry.add_to_hass(hass)
    return SmgwCoordinator(hass, entry, _FetchStub(exc, result))


async def _nightly_fetch(coord: SmgwCoordinator) -> list:
    """Run the scheduled fetch; return the retries it scheduled."""
    retries: list = []

    def _later(_hass, delay, _action):
        retries.append(delay)
        return lambda: None

    with patch(
        "custom_components.smgw_han.coordinator.async_call_later", _later
    ):
        await coord._handle_daily_fetch(dt_util.now())
    return retries


def _issue(hass: HomeAssistant, issue_id: str):
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


async def test_the_notice_explains_in_german(hass: HomeAssistant):
    hass.config.language = "de"
    message = "No answer from the SMGW within 30 s (step: login): ReadTimeout('')"
    coord = _coordinator(
        hass,
        SmgwConnectionError(
            message,
            reason=sc.REASON_NO_ANSWER,
            step=sc.STEP_LOGIN,
            seconds="30",
        ),
    )

    assert await _nightly_fetch(coord)  # retried as before

    issue = _issue(hass, coord._fetch_issue_id)
    assert issue.translation_key == ISSUE_FETCH_RETRYING
    assert issue.translation_placeholders["reason"] == (
        "Das SMGW hat bei der Anmeldung nicht innerhalb von 30 Sekunden "
        "geantwortet (Timeout)."
    )
    assert issue.translation_placeholders["detail"] == message
    await coord.async_unload()


async def test_the_notice_explains_in_english(hass: HomeAssistant):
    coord = _coordinator(
        hass,
        SmgwConnectionError(
            "HTTP error 500 (Internal Server Error) (step: meter_values)",
            reason=sc.REASON_HTTP_ERROR,
            step=sc.STEP_METER_VALUES,
            status="500",
            status_text="Internal Server Error",
        ),
    )

    await _nightly_fetch(coord)

    issue = _issue(hass, coord._fetch_issue_id)
    assert issue.translation_placeholders["reason"] == (
        "The SMGW answered while fetching the meter readings with HTTP error "
        "code 500 (Internal Server Error)."
    )
    await coord.async_unload()


async def test_a_quoted_page_reaches_the_notice(hass: HomeAssistant):
    hass.config.language = "de"
    coord = _coordinator(
        hass,
        SmgwParseError(
            "Meter values table not found in SMGW response: 'Interner Fehler'",
            reason=sc.REASON_NO_VALUES_TABLE,
            detail="Meter values table not found in SMGW response",
            page="Interner Fehler",
        ),
    )

    await _nightly_fetch(coord)

    placeholders = _issue(hass, coord._fetch_issue_id).translation_placeholders
    assert placeholders["reason"].endswith("Text der Seite: „Interner Fehler“")
    assert placeholders["detail"] == "Meter values table not found in SMGW response"
    await coord.async_unload()


async def test_an_error_without_reason_shows_its_message(hass: HomeAssistant):
    coord = _coordinator(hass, SmgwConnectionError("down"))

    await _nightly_fetch(coord)

    placeholders = _issue(hass, coord._fetch_issue_id).translation_placeholders
    assert placeholders["reason"] == "down"
    assert placeholders["detail"] == "down"
    await coord.async_unload()


async def test_the_final_notice_names_the_reason_too(hass: HomeAssistant):
    coord = _coordinator(hass)
    fetch_time = coord._configured_fetch_time()
    almost_due = dt_util.now().replace(
        hour=fetch_time.hour, minute=fetch_time.minute, second=0
    ) - timedelta(minutes=1)

    with patch(
        "custom_components.smgw_han.coordinator.dt_util.now",
        lambda: almost_due,
    ):
        coord._schedule_retry(
            FetchFailed("x", reason="Grund", detail="Detail"), DAY
        )

    issue = _issue(hass, coord._fetch_issue_id)
    assert issue.translation_key == ISSUE_FETCH_FAILED
    assert issue.translation_placeholders["reason"] == "Grund"
    assert issue.translation_placeholders["detail"] == "Detail"


@pytest.mark.parametrize(
    ("available", "key"),
    [
        ([METER_B], ISSUE_METER_MISSING),
        ([METER_B, "1abc0000000003"], ISSUE_METER_MISSING_SEVERAL),
    ],
)
async def test_a_vanished_meter_gets_its_own_notice(
    hass: HomeAssistant, available: list[str], key: str
):
    coord = _coordinator(hass, SmgwMeterMissingError(METER_A, available))

    retries = await _nightly_fetch(coord)

    assert retries == []  # no retries every two hours
    issue = _issue(hass, coord._meter_issue_id)
    assert issue.translation_key == key
    # In the user's own Home Assistant the meter numbers stand in full.
    assert issue.translation_placeholders == {
        "configured": METER_A,
        "available": ", ".join(available),
    }
    assert _issue(hass, coord._fetch_issue_id) is None
    await coord.async_unload()


async def test_a_found_meter_clears_the_notice(hass: HomeAssistant):
    coord = _coordinator(hass, SmgwNoDataError("empty"))
    ir.async_create_issue(
        hass, DOMAIN, coord._meter_issue_id,
        is_fixable=False, severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_METER_MISSING,
        translation_placeholders={"configured": "x", "available": "y"},
    )

    await coord._async_do_daily_fetch()

    assert _issue(hass, coord._meter_issue_id) is None


async def test_removing_the_entry_clears_the_meter_notice(hass: HomeAssistant):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_METER_ID: METER_A})
    entry.add_to_hass(hass)
    issue_id = meter_issue_id(entry.entry_id)
    ir.async_create_issue(
        hass, DOMAIN, issue_id,
        is_fixable=False, severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_METER_MISSING,
        translation_placeholders={"configured": "x", "available": "y"},
    )

    await async_remove_entry(hass, entry)

    assert _issue(hass, issue_id) is None


# --- The texts fit the code ------------------------------------------------

# Every placeholder the client may pass to a reason.
_CLIENT_PLACEHOLDERS = {
    "host": "h", "step": "s", "seconds": "30", "status": "500",
    "status_text": "t", "page": "p",
}


@pytest.mark.parametrize(
    "path",
    ["strings.json", "translations/en.json", "translations/de.json"],
)
def test_every_reason_and_step_has_a_text(path: str):
    data = json.loads((COMPONENT / path).read_text(encoding="utf-8"))
    exceptions = data["exceptions"]
    reasons = [v for k, v in vars(sc).items() if k.startswith("REASON_")]
    steps = [v for k, v in vars(sc).items() if k.startswith("STEP_")]
    assert len(reasons) == 11 and len(steps) == 4
    for reason in reasons:
        exceptions[reason]["message"].format(**_CLIENT_PLACEHOLDERS)
    for step in steps:
        assert exceptions[f"step_{step}"]["message"]
    assert "{reason}" in exceptions["setup_fetch_failed"]["message"]

    issues = data["issues"]
    for key in (ISSUE_FETCH_RETRYING, ISSUE_FETCH_FAILED):
        names = set(re.findall(r"{(\w+)}", issues[key]["description"]))
        assert {"reason", "detail"} <= names and "error" not in names
    for key in (ISSUE_METER_MISSING, ISSUE_METER_MISSING_SEVERAL):
        for part in ("title", "description"):
            names = set(re.findall(r"{(\w+)}", issues[key][part]))
            assert names <= {"configured", "available"}
