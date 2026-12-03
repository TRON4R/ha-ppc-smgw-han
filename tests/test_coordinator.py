"""Tests for SmgwCoordinator error mapping and the no-data repair issue."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta

import pytest
from freezegun import freeze_time
from unittest.mock import AsyncMock, patch
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from ha_testing import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.smgw_han import async_remove_entry, gateway_lock
from custom_components.smgw_han.const import (
    CONF_INSTANCE_ID,
    CONF_METER_ID,
    CONF_TARIFF_ZONES,
    CONF_UPDATE_TIME,
    CONF_ZONE_SCHEDULE,
    DOMAIN,
    ISSUE_FETCH_FAILED,
    ISSUE_FETCH_RETRYING,
    RETRY_DELAYS_MINUTES,
    SENSOR_DAILY_CONSUMPTION_TOTAL,
    SENSOR_DAILY_FEEDIN_TOTAL,
    OBIS_EXPORT,
    OBIS_IMPORT,
    SENSOR_DATE,
    SENSOR_METER_CONSUMPTION_PREV_DAY_CLOSE,
    SENSOR_METER_FEEDIN_PREV_DAY_CLOSE,
    STALE_DAYS_THRESHOLD,
    STORE_VERSION,
)
from custom_components.smgw_han.coordinator import (
    SmgwCoordinator,
    data_gap_notification_id,
    fetch_issue_id,
    no_data_issue_id,
)
from custom_components.smgw_han.smgw_client import (
    DailyData,
    MeterReading,
    SmgwAuthError,
    SmgwClient,
    SmgwClientError,
    SmgwConnectionError,
    SmgwNoDataError,
    SmgwServerError,
)


@pytest.fixture(autouse=True)
def _enable(enable_custom_integrations):
    yield


class _StubClient:
    """Client stub whose CMS download always raises the given exception."""

    firmware_version = None  # the login page named none
    gateway_id = None  # no signed answer yet

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def async_download_cms(self, from_dt, to_dt, target_meter_id=None):
        raise self._exc

    async def close(self):
        pass


def _coordinator(hass: HomeAssistant, exc: Exception) -> SmgwCoordinator:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_METER_ID: "M"})
    entry.add_to_hass(hass)
    return SmgwCoordinator(hass, entry, _StubClient(exc))


class _FetchStub:
    """Client stub for the daily fetch: returns ``result`` or raises ``exc``."""

    firmware_version = None  # the login page named none
    gateway_id = None  # no signed answer yet

    def __init__(self, *, result: DailyData | None = None,
                 exc: Exception | None = None) -> None:
        self._result = result
        self._exc = exc
        self.calls = 0
        self.known_registers = None

    async def async_fetch_daily_data(
        self, target_date, zones=None, target_meter_id=None,
        known_registers=frozenset(),
    ):
        self.calls += 1
        self.known_registers = known_registers
        if self._exc is not None:
            raise self._exc
        return self._result

    async def close(self):
        pass


def _fetch_coordinator(
    hass: HomeAssistant, stub: _FetchStub
) -> SmgwCoordinator:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_METER_ID: "M"})
    entry.add_to_hass(hass)
    return SmgwCoordinator(hass, entry, stub)


def _daily_data(target_date) -> DailyData:
    return DailyData(
        date=target_date,
        import_boundaries=[1000.0, 1002.5, 1010.0],
        export_midnight=500.0,
        export_next_midnight=503.0,
        zone_totals={"Zeitfenster 1": 2.5, "Zeitfenster 2": 7.5},
        daily_import_total=10.0,
        daily_export_total=3.0,
    )


def test_daily_data_to_dict_generates_slot_and_switch_keys():
    # 3 zones over 4 segments (one name repeated): slot index follows first
    # appearance, inner boundaries become switch_{n}.
    dd = DailyData(
        date=datetime(2026, 5, 15).date(),
        import_boundaries=[1000.0, 1001.0, 1003.0, 1006.0, 1010.0],
        export_midnight=500.0,
        export_next_midnight=503.0,
        zone_totals={"Standard": 6.0, "Niedrig": 2.0, "Hoch": 2.0},
        daily_import_total=10.0,
        daily_export_total=3.0,
    )
    data = SmgwCoordinator._daily_data_to_dict(dd)
    assert data["daily_consumption_slot_1"] == 6.0  # Standard
    assert data["daily_consumption_slot_2"] == 2.0  # Niedrig
    assert data["daily_consumption_slot_3"] == 2.0  # Hoch
    assert "daily_consumption_slot_4" not in data
    assert data["meter_consumption_prev_day_close"] == 1010.0  # closing (#35)
    assert data["meter_consumption_switch_1"] == 1001.0
    assert data["meter_consumption_switch_2"] == 1003.0
    assert data["meter_consumption_switch_3"] == 1006.0
    assert "meter_consumption_switch_4" not in data
    assert data["daily_consumption_total"] == 10.0
    assert data["daily_feedin_total"] == 3.0


def test_daily_data_to_dict_single_zone_has_no_switch_key():
    dd = DailyData(
        date=datetime(2026, 5, 15).date(),
        import_boundaries=[1000.0, 1010.0],
        export_midnight=500.0,
        export_next_midnight=503.0,
        zone_totals={"Standard": 10.0},
        daily_import_total=10.0,
        daily_export_total=3.0,
    )
    data = SmgwCoordinator._daily_data_to_dict(dd)
    assert data["daily_consumption_slot_1"] == 10.0
    assert "daily_consumption_slot_2" not in data
    assert not any(key.startswith("meter_consumption_switch_") for key in data)
    assert data["meter_consumption_prev_day_close"] == 1010.0


async def test_prev_day_close_sensors_report_day_end(hass: HomeAssistant):
    """Endstand Vortag = closing reading of the fetched day, not opening.

    Regression test for issue #35: the sensors published the opening
    boundary (midnight at the START of the fetched day = close of the day
    before), making the value 24 h staler than the entity name promises.
    """
    yesterday = dt_util.now().date() - timedelta(days=1)
    coord = _fetch_coordinator(
        hass, _FetchStub(result=_daily_data(yesterday))
    )

    await coord._async_do_daily_fetch()

    assert coord.data[SENSOR_METER_CONSUMPTION_PREV_DAY_CLOSE] == 1010.0
    assert coord.data[SENSOR_METER_FEEDIN_PREV_DAY_CLOSE] == 503.0
    # The tariff-switch reading belongs to the fetched day itself and was
    # never affected — it must stay the inner boundary.
    assert coord.data["meter_consumption_switch_1"] == 1002.5


async def test_unknown_feedin_is_published_as_unknown(hass: HomeAssistant):
    """A day whose feed-in could not be computed still publishes consumption."""
    yesterday = dt_util.now().date() - timedelta(days=1)
    daily = _daily_data(yesterday)
    daily.export_next_midnight = None
    daily.daily_export_total = None
    coord = _fetch_coordinator(hass, _FetchStub(result=daily))

    assert await coord._async_do_daily_fetch() is True

    assert coord.data[SENSOR_DATE] == yesterday.isoformat()
    assert coord.data[SENSOR_DAILY_CONSUMPTION_TOTAL] == 10.0
    assert coord.data[SENSOR_METER_CONSUMPTION_PREV_DAY_CLOSE] == 1010.0
    assert coord.data[SENSOR_DAILY_FEEDIN_TOTAL] is None
    assert coord.data[SENSOR_METER_FEEDIN_PREV_DAY_CLOSE] is None


async def test_no_data_creates_repair_issue_and_keeps_data(hass: HomeAssistant):
    coord = _fetch_coordinator(hass, _FetchStub(exc=SmgwNoDataError("empty")))
    # Existing (older) data must survive a no-data fetch untouched.
    old = {SENSOR_DATE: "2000-01-01", "daily_consumption_total": 1.23}
    coord.async_set_updated_data(dict(old))

    await coord._async_do_daily_fetch()  # must NOT raise

    reg = ir.async_get(hass)
    issue = reg.async_get_issue(DOMAIN, coord._no_data_issue_id)
    assert issue is not None
    assert issue.translation_placeholders["last_date"] == "2000-01-01"
    assert coord.data == old  # sensor values untouched


async def test_no_data_on_the_first_fetch_names_no_last_day(hass: HomeAssistant):
    # A setup whose very first fetch finds no values has no last successful
    # day: the notice says so instead of showing a bare dash.
    hass.config.language = "de"
    coord = _fetch_coordinator(hass, _FetchStub(exc=SmgwNoDataError("empty")))

    await coord._async_do_daily_fetch()

    issue = ir.async_get(hass).async_get_issue(DOMAIN, coord._no_data_issue_id)
    assert issue.translation_placeholders["last_date"] == "noch kein Tag"


async def test_successful_fetch_clears_repair_issue(hass: HomeAssistant):
    yesterday = dt_util.now().date() - timedelta(days=1)
    coord = _fetch_coordinator(
        hass, _FetchStub(result=_daily_data(yesterday))
    )
    # Pre-existing issue from an earlier no-data night.
    ir.async_create_issue(
        hass, DOMAIN, coord._no_data_issue_id,
        is_fixable=False, severity=ir.IssueSeverity.WARNING,
        translation_key="no_recent_data",
        translation_placeholders={"date": "x", "last_date": "y"},
    )

    await coord._async_do_daily_fetch()

    reg = ir.async_get(hass)
    assert reg.async_get_issue(DOMAIN, coord._no_data_issue_id) is None
    assert coord.data[SENSOR_DATE] == yesterday.isoformat()


async def test_auth_error_raises_config_entry_auth_failed(hass: HomeAssistant):
    coord = _fetch_coordinator(hass, _FetchStub(exc=SmgwAuthError("bad")))
    with pytest.raises(ConfigEntryAuthFailed):
        await coord._async_do_daily_fetch()
    reg = ir.async_get(hass)
    assert reg.async_get_issue(DOMAIN, coord._no_data_issue_id) is None


async def test_connection_error_raises_update_failed(hass: HomeAssistant):
    coord = _fetch_coordinator(
        hass, _FetchStub(exc=SmgwConnectionError("down"))
    )
    with pytest.raises(UpdateFailed):
        await coord._async_do_daily_fetch()
    reg = ir.async_get(hass)
    assert reg.async_get_issue(DOMAIN, coord._no_data_issue_id) is None


async def test_remove_entry_clears_repair_issue(hass: HomeAssistant):
    # An active no-data issue must not survive removal of the config entry.
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_METER_ID: "M"})
    entry.add_to_hass(hass)
    issue_id = no_data_issue_id(entry.entry_id)
    ir.async_create_issue(
        hass, DOMAIN, issue_id,
        is_fixable=False, severity=ir.IssueSeverity.WARNING,
        translation_key="no_recent_data",
        translation_placeholders={"date": "x", "last_date": "y"},
    )
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    await async_remove_entry(hass, entry)

    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


# ---------------------------------------------------------------------------
# Zone-change cache handling (async_setup) + startup retry semantics
# ---------------------------------------------------------------------------

OLD_ZONES = [
    {"time": "00:00", "name": "Go"},
    {"time": "05:00", "name": "Standard"},
]
NEW_ZONES = [
    {"time": "00:00", "name": "Nacht"},
    {"time": "06:00", "name": "Tag"},
]


def _stored_day(zones: list[dict], day: str) -> dict:
    return {
        SENSOR_DATE: day,
        "daily_consumption_total": 10.0,
        "daily_consumption_slot_1": 2.5,
        "daily_consumption_slot_2": 7.5,
        "daily_feedin_total": 3.0,
        "meter_consumption_prev_day_close": 1000.0,
        "meter_consumption_switch_1": 1002.5,
        "meter_feedin_prev_day_close": 500.0,
        "_tariff_zones": zones,
    }


def _coordinator_with_store(
    hass: HomeAssistant,
    hass_storage: dict,
    stub: _FetchStub,
    entry_zones: list[dict],
    stored: dict | None,
    update_time: str | None = None,
) -> SmgwCoordinator:
    data = {CONF_METER_ID: "M", CONF_TARIFF_ZONES: entry_zones}
    if update_time is not None:
        data[CONF_UPDATE_TIME] = update_time
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.add_to_hass(hass)
    if stored is not None:
        key = f"{DOMAIN}_{entry.entry_id}"
        hass_storage[key] = {
            "version": STORE_VERSION,
            "minor_version": 1,
            "key": key,
            "data": stored,
        }
    return SmgwCoordinator(hass, entry, stub)


def _day_with_registers(target_date, *obis_codes) -> DailyData:
    """The standard test day, with one raw reading per given register."""
    daily = _daily_data(target_date)
    daily.raw_readings = [
        MeterReading(
            timestamp=datetime.combine(target_date, time(0, 0, 1)),
            obis_code=obis,
            value=1.0,
            unit="kWh",
            quality="valid",
        )
        for obis in obis_codes
    ]
    return daily


async def test_delivered_registers_are_remembered(
    hass: HomeAssistant, hass_storage: dict
):
    """A register once delivered makes a day without it a gap, not "none"."""
    yesterday = dt_util.now().date() - timedelta(days=1)
    stub = _FetchStub(
        result=_day_with_registers(yesterday, OBIS_IMPORT, OBIS_EXPORT)
    )
    coord = _fetch_coordinator(hass, stub)

    await coord._async_do_daily_fetch()
    assert stub.known_registers == frozenset()  # nothing known yet

    stored = hass_storage[f"{DOMAIN}_{coord.config_entry.entry_id}"]["data"]
    assert stored["_registers"] == {
        "meter": "M",
        "obis": sorted([OBIS_EXPORT, OBIS_IMPORT]),
    }
    # The meter number stays out of coordinator.data, which the diagnostics
    # file shows in full.
    assert "_registers" not in coord.data

    # The next day's fetch (an older stored day, so it is not skipped).
    coord.async_set_updated_data({**coord.data, SENSOR_DATE: "2000-01-01"})
    await coord._async_do_daily_fetch()
    assert stub.calls == 2
    assert stub.known_registers == {OBIS_IMPORT, OBIS_EXPORT}


@pytest.mark.parametrize(
    ("registers", "feedin_close", "expected"),
    [
        # Written for the meter configured now: taken over.
        ({"meter": "M", "obis": [OBIS_EXPORT, OBIS_IMPORT]}, 500.0,
         {OBIS_IMPORT, OBIS_EXPORT}),
        # Written for the meter before a swap: the new one starts afresh.
        ({"meter": "OLD", "obis": [OBIS_EXPORT, OBIS_IMPORT]}, 500.0, set()),
        # Store from 3.9.6 or older: positive closing readings tell.
        (None, 500.0, {OBIS_IMPORT, OBIS_EXPORT}),
        # ... and a meter without PV keeps "no feed-in register".
        (None, 0.0, {OBIS_IMPORT}),
        # An unknown last value tells nothing.
        (None, None, {OBIS_IMPORT}),
    ],
)
async def test_remembered_registers_are_restored(
    hass: HomeAssistant, hass_storage: dict, registers, feedin_close, expected
):
    yesterday = (dt_util.now().date() - timedelta(days=1)).isoformat()
    stored = _stored_day(OLD_ZONES, yesterday)
    stored["meter_feedin_prev_day_close"] = feedin_close
    if registers is not None:
        stored["_registers"] = registers
    coord = _coordinator_with_store(
        hass, hass_storage, _FetchStub(), OLD_ZONES, stored
    )

    await coord.async_setup()

    assert coord._known_registers == expected
    assert "_registers" not in coord.data
    await coord.async_unload()


async def test_zone_change_withholds_stale_zone_values_on_no_data(
    hass: HomeAssistant, hass_storage: dict
):
    # Cached day was computed with OLD zones, entry now has NEW zones, and
    # the refetch yields no data: the per-zone values must NOT be published
    # under the new zone names; zone-independent values are kept.
    yesterday = (dt_util.now().date() - timedelta(days=1)).isoformat()
    stub = _FetchStub(exc=SmgwNoDataError("empty"))
    coord = _coordinator_with_store(
        hass, hass_storage, stub, NEW_ZONES, _stored_day(OLD_ZONES, yesterday)
    )

    await coord.async_setup()

    assert "daily_consumption_slot_1" not in coord.data
    assert "daily_consumption_slot_2" not in coord.data
    assert "meter_consumption_switch_1" not in coord.data
    assert coord.data["daily_consumption_total"] == 10.0
    assert coord.data["meter_consumption_prev_day_close"] == 1000.0
    reg = ir.async_get(hass)
    assert reg.async_get_issue(DOMAIN, coord._no_data_issue_id) is not None
    await coord.async_unload()


async def test_zone_change_withholds_stale_zone_values_on_connection_error(
    hass: HomeAssistant, hass_storage: dict
):
    yesterday = (dt_util.now().date() - timedelta(days=1)).isoformat()
    stub = _FetchStub(exc=SmgwConnectionError("down"))
    coord = _coordinator_with_store(
        hass, hass_storage, stub, NEW_ZONES, _stored_day(OLD_ZONES, yesterday)
    )

    # Cached (stripped) data exists -> setup must NOT raise; the retry
    # chain takes over from here (see the startup test below).
    await coord.async_setup()

    assert "daily_consumption_slot_1" not in coord.data
    assert coord.data["daily_consumption_total"] == 10.0
    await coord.async_unload()


async def test_zone_change_withholds_stale_zone_values_on_auth_error(
    hass: HomeAssistant, hass_storage: dict
):
    yesterday = (dt_util.now().date() - timedelta(days=1)).isoformat()
    stub = _FetchStub(exc=SmgwAuthError("bad"))
    coord = _coordinator_with_store(
        hass, hass_storage, stub, NEW_ZONES, _stored_day(OLD_ZONES, yesterday)
    )

    with pytest.raises(ConfigEntryAuthFailed):
        await coord.async_setup()

    # The stripped cache was published before the fetch attempt.
    assert "daily_consumption_slot_1" not in coord.data
    assert coord.data["daily_consumption_total"] == 10.0
    # Aborted setup must not leave a daily time listener behind.
    assert coord._unsub_time_listener is None


async def test_matching_zones_keep_cached_slot_values(
    hass: HomeAssistant, hass_storage: dict
):
    yesterday = (dt_util.now().date() - timedelta(days=1)).isoformat()
    stub = _FetchStub(result=None)
    coord = _coordinator_with_store(
        hass, hass_storage, stub, OLD_ZONES, _stored_day(OLD_ZONES, yesterday)
    )

    await coord.async_setup()

    assert coord.data["daily_consumption_slot_1"] == 2.5
    assert coord.data["daily_consumption_slot_2"] == 7.5
    assert stub.calls == 0  # nothing changed -> no fetch
    assert coord._unsub_time_listener is not None  # successful setup schedules
    await coord.async_unload()


class _DayRecordingStub(_FetchStub):
    """Fetch stub that also records which day was asked for."""

    def __init__(self) -> None:
        super().__init__(exc=SmgwNoDataError("not needed for the test"))
        self.days: list[date] = []

    async def async_fetch_daily_data(
        self, target_date, zones=None, target_meter_id=None,
    ):
        self.days.append(target_date)
        return await super().async_fetch_daily_data(
            target_date, zones, target_meter_id
        )


@pytest.mark.parametrize(
    ("update_time", "now", "stored_day", "expected_days"),
    [
        # 19:00 fetch, restart at noon (e.g. a Core update): yesterday's run
        # is still to come, so the cached day before yesterday is current.
        ("19:00:00", "2026-12-03T12:00:00+01:00", "2026-12-01", []),
        # Same restart after 19:00: the run for yesterday is overdue.
        ("19:00:00", "2026-12-03T19:30:00+01:00", "2026-12-01", [date(2026, 12, 2)]),
        # Restart at noon with an older cache: only the due day is caught up.
        ("19:00:00", "2026-12-03T12:00:00+01:00", "2026-11-30", [date(2026, 12, 1)]),
        # Default 00:15 fetch: unchanged, yesterday is due all day long ...
        ("00:15:00", "2026-12-03T12:00:00+01:00", "2026-12-01", [date(2026, 12, 2)]),
        # ... except before 00:15, when its run has not happened yet.
        ("00:15:00", "2026-12-03T00:05:00+01:00", "2026-12-01", []),
        # Fetch time moved from 00:15 to 19:00 after the cache was written:
        # a NEWER cached day than the due one is kept, never refetched.
        ("19:00:00", "2026-12-03T12:00:00+01:00", "2026-12-02", []),
    ],
)
async def test_startup_fetch_respects_the_fetch_time(
    hass: HomeAssistant,
    hass_storage: dict,
    update_time: str,
    now: str,
    stored_day: str,
    expected_days: list[date],
):
    await hass.config.async_set_time_zone("Europe/Berlin")
    stub = _DayRecordingStub()
    coord = _coordinator_with_store(
        hass,
        hass_storage,
        stub,
        OLD_ZONES,
        _stored_day(OLD_ZONES, stored_day),
        update_time=update_time,
    )

    with freeze_time(datetime.fromisoformat(now)):
        await coord.async_setup()

    assert stub.days == expected_days
    await coord.async_unload()


async def test_no_cache_and_connection_error_raises_not_ready(
    hass: HomeAssistant, hass_storage: dict
):
    # Fresh install, SMGW temporarily unreachable: fail setup so HA retries
    # with backoff instead of leaving empty sensors until the nightly fetch.
    stub = _FetchStub(exc=SmgwConnectionError("down"))
    coord = _coordinator_with_store(hass, hass_storage, stub, OLD_ZONES, None)

    with pytest.raises(ConfigEntryNotReady) as err:
        await coord.async_setup()
    # Aborted setup must not leave a daily time listener behind (HA retries
    # would otherwise pile up orphaned listeners on discarded coordinators).
    assert coord._unsub_time_listener is None
    # The card shows the translated reason, the log the English message.
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "setup_fetch_failed"
    assert err.value.translation_placeholders == {"reason": "down"}
    assert str(err.value).startswith("Initial SMGW fetch failed: ")


async def test_no_cache_and_no_data_loads_with_repair_issue(
    hass: HomeAssistant, hass_storage: dict
):
    # Fresh install against a gateway without daily values: NOT a setup
    # failure — the integration loads and the repair issue explains why.
    stub = _FetchStub(exc=SmgwNoDataError("empty"))
    coord = _coordinator_with_store(hass, hass_storage, stub, OLD_ZONES, None)

    await coord.async_setup()

    reg = ir.async_get(hass)
    assert reg.async_get_issue(DOMAIN, coord._no_data_issue_id) is not None
    await coord.async_unload()


# ---------------------------------------------------------------------------
# Gateway-wide session lock
# ---------------------------------------------------------------------------


async def test_gateway_lock_shared_per_gateway_and_login(hass: HomeAssistant):
    lock_a = gateway_lock(hass, "https://gw/cgi-bin/hanservice.cgi", "user")
    lock_b = gateway_lock(hass, "https://gw/cgi-bin/hanservice.cgi/", "user")
    lock_c = gateway_lock(hass, "https://gw/cgi-bin/hanservice.cgi", "other")
    assert lock_a is lock_b  # trailing slash normalized -> same gateway
    assert lock_a is not lock_c  # different login -> own lock


async def test_shared_lock_serializes_two_clients():
    # Two config entries on the same gateway share one injected lock: their
    # SMGW sessions must never overlap.
    lock = asyncio.Lock()
    client_1 = SmgwClient("https://gw", "user", "pw", lock=lock)
    client_2 = SmgwClient("https://gw", "user", "pw", lock=lock)

    active = 0
    overlap = False

    async def fake_locked(*args, **kwargs):
        nonlocal active, overlap
        active += 1
        if active > 1:
            overlap = True
        await asyncio.sleep(0)
        active -= 1
        return None

    client_1._fetch_daily_data_locked = fake_locked
    client_2._fetch_daily_data_locked = fake_locked

    zones = [(time(0, 0), "Go"), (time(5, 0), "Standard")]
    await asyncio.gather(
        client_1.async_fetch_daily_data(date(2026, 5, 15), zones),
        client_2.async_fetch_daily_data(date(2026, 5, 15), zones),
    )
    assert not overlap


async def test_server_error_maps_to_no_data(hass: HomeAssistant):
    coord = _coordinator(hass, SmgwServerError("HTTP error: 500"))
    with pytest.raises(ServiceValidationError) as ei:
        await coord.async_download_cms(
            datetime(2025, 1, 1), datetime(2025, 1, 2)
        )
    assert ei.value.translation_key == "no_data_in_range"


async def test_auth_error_maps_to_home_assistant_error(hass: HomeAssistant):
    coord = _coordinator(hass, SmgwAuthError("bad"))
    with pytest.raises(HomeAssistantError) as ei:
        await coord.async_download_cms(
            datetime(2025, 1, 1), datetime(2025, 1, 2)
        )
    assert not isinstance(ei.value, ServiceValidationError)
    assert ei.value.translation_key == "cms_auth_failed"


async def test_other_client_error_maps_to_home_assistant_error(
    hass: HomeAssistant,
):
    coord = _coordinator(hass, SmgwClientError("boom"))
    with pytest.raises(HomeAssistantError) as ei:
        await coord.async_download_cms(
            datetime(2025, 1, 1), datetime(2025, 1, 2)
        )
    assert not isinstance(ei.value, ServiceValidationError)
    assert ei.value.translation_key == "cms_download_failed"


# --------------------------------------------------------------------------
# Nightly-fetch retry with backoff (v3.2.0)
#
# A failed 00:15 fetch used to wait a full day. It now retries on a widening
# schedule so a fault the user only fixes in the morning is picked up
# automatically. Auth failures are excluded on purpose, and a pending retry
# must never outlive the coordinator.
# --------------------------------------------------------------------------


class _FailThenSucceedStub(_FetchStub):
    """Fails the first ``fail_times`` calls, then returns ``result``."""

    def __init__(self, *, result, exc: Exception, fail_times: int) -> None:
        super().__init__(result=result)
        self._fail_exc = exc
        self._fail_times = fail_times

    async def async_fetch_daily_data(self, *args, **kwargs):
        self.calls += 1
        if self.calls <= self._fail_times:
            raise self._fail_exc
        return self._result


async def test_failed_fetch_schedules_a_retry(hass: HomeAssistant):
    coord = _fetch_coordinator(
        hass, _FetchStub(exc=SmgwConnectionError("gateway down"))
    )

    await coord._handle_daily_fetch(dt_util.now())

    assert coord._unsub_retry is not None
    assert coord._retry_attempt == 1
    await coord.async_unload()


async def test_retry_backoff_widens_then_gives_up_before_next_fetch(
    hass: HomeAssistant,
):
    """Delays follow RETRY_DELAYS_MINUTES and stop before the next run."""
    coord = _fetch_coordinator(
        hass, _FetchStub(exc=SmgwConnectionError("still down"))
    )
    delays: list[float] = []
    # A clock that actually advances — without it the cutoff ("the next
    # scheduled run is due") can never be reached and the series is endless.
    clock = {"now": dt_util.now().replace(hour=0, minute=15, second=0)}

    def _capture(_hass, delay, _action):
        delays.append(delay)
        clock["now"] += timedelta(seconds=delay)
        return lambda: None

    with (
        patch(
            "custom_components.smgw_han.coordinator.async_call_later", _capture
        ),
        patch(
            "custom_components.smgw_han.coordinator.dt_util.now",
            lambda: clock["now"],
        ),
    ):
        await coord._handle_daily_fetch(clock["now"])
        for _ in range(50):  # generous upper bound; must terminate earlier
            if coord._retry_attempt == 0:
                break
            await coord._run_fetch_with_retry(_target(coord))

    assert [d / 60 for d in delays[:4]] == list(RETRY_DELAYS_MINUTES)
    # The last delay repeats, and the series terminates on its own well
    # before the next daily run rather than running for ever.
    assert delays[-1] / 60 == RETRY_DELAYS_MINUTES[-1]
    assert coord._retry_attempt == 0
    assert 10 < len(delays) < 20, len(delays)
    await coord.async_unload()


async def test_successful_retry_resets_the_counter(hass: HomeAssistant):
    yesterday = dt_util.now().date() - timedelta(days=1)
    stub = _FailThenSucceedStub(
        result=_daily_data(yesterday),
        exc=SmgwConnectionError("brief hiccup"),
        fail_times=1,
    )
    coord = _fetch_coordinator(hass, stub)

    with patch(
        "custom_components.smgw_han.coordinator.async_call_later",
        lambda _h, _d, _a: (lambda: None),
    ):
        await coord._handle_daily_fetch(dt_util.now())
        assert coord._retry_attempt == 1
        await coord._run_fetch_with_retry(_target(coord))  # the retry itself

    assert coord._retry_attempt == 0
    assert coord.data[SENSOR_DATE] == yesterday.isoformat()
    await coord.async_unload()


async def test_auth_failure_does_not_retry(hass: HomeAssistant):
    """Repeated logins could lock the HAN account — reauth is the only path."""
    coord = _fetch_coordinator(hass, _FetchStub(exc=SmgwAuthError("bad pw")))

    await coord._handle_daily_fetch(dt_util.now())

    assert coord._unsub_retry is None
    assert coord._retry_attempt == 0
    await coord.async_unload()


async def test_no_data_does_not_retry(hass: HomeAssistant):
    """The gateway answered fine; a retry cannot conjure up missing values."""
    coord = _fetch_coordinator(hass, _FetchStub(exc=SmgwNoDataError("empty")))

    await coord._handle_daily_fetch(dt_util.now())

    assert coord._unsub_retry is None
    assert coord._retry_attempt == 0
    reg = ir.async_get(hass)
    assert reg.async_get_issue(DOMAIN, coord._no_data_issue_id) is not None
    await coord.async_unload()


async def test_unload_cancels_a_pending_retry(hass: HomeAssistant):
    """A stray timer on a discarded coordinator is the leak class from beta.3."""
    cancelled = []
    coord = _fetch_coordinator(
        hass, _FetchStub(exc=SmgwConnectionError("down"))
    )

    with patch(
        "custom_components.smgw_han.coordinator.async_call_later",
        lambda _h, _d, _a: (lambda: cancelled.append(True)),
    ):
        await coord._handle_daily_fetch(dt_util.now())
    assert coord._unsub_retry is not None

    await coord.async_unload()

    assert coord._unsub_retry is None
    assert cancelled == [True]


async def test_scheduled_fetch_cancels_a_leftover_retry(hass: HomeAssistant):
    """The regular run supersedes any retry still pending from before."""
    cancelled = []
    coord = _fetch_coordinator(
        hass, _FetchStub(exc=SmgwConnectionError("down"))
    )

    with patch(
        "custom_components.smgw_han.coordinator.async_call_later",
        lambda _h, _d, _a: (lambda: cancelled.append(True)),
    ):
        await coord._handle_daily_fetch(dt_util.now())
        await coord._handle_daily_fetch(dt_util.now())

    assert cancelled == [True]  # the first retry was dropped
    await coord.async_unload()


def _target(coord) -> date:
    """The day the coordinator's retry chain is currently recovering."""
    return dt_util.now().date() - timedelta(days=1)


async def test_retry_chain_keeps_its_target_day_across_midnight(
    hass: HomeAssistant,
):
    """A chain started in the evening must not silently switch days.

    Regression for the review finding on PR #43: each attempt recomputed
    "yesterday", so with a late configured fetch time the chain crossed
    midnight and started fetching a *different* day — leaving the day it was
    meant to recover missing for good (the next scheduled run then skips it
    as "already have data").
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_METER_ID: "M", CONF_UPDATE_TIME: "23:30:00"},
    )
    entry.add_to_hass(hass)
    stub = _FetchStub(exc=SmgwConnectionError("down"))
    requested: list[date] = []

    async def _record(target_date, *args, **kwargs):
        requested.append(target_date)
        raise SmgwConnectionError("down")

    stub.async_fetch_daily_data = _record
    coord = SmgwCoordinator(hass, entry, stub)

    start = dt_util.now().replace(
        month=7, day=28, hour=23, minute=30, second=0, microsecond=0
    )
    clock = {"now": start}

    # Keep the real callback (a functools.partial carrying the target day) and
    # fire THAT, so the whole chain is exercised — not just the signature.
    pending: list = []

    def _capture(_hass, delay, action):
        clock["now"] += timedelta(seconds=delay)
        pending.append(action)
        return lambda: None

    with (
        patch(
            "custom_components.smgw_han.coordinator.async_call_later", _capture
        ),
        patch(
            "custom_components.smgw_han.coordinator.dt_util.now",
            lambda: clock["now"],
        ),
    ):
        await coord._handle_daily_fetch(start)
        for _ in range(4):  # far enough to cross midnight
            assert pending, "no retry was scheduled"
            await pending.pop(0)(clock["now"])

    # Attempts ran on both sides of midnight ...
    assert clock["now"].day == 29, clock["now"]
    # ... yet every single one asked for the day the chain started for.
    assert requested, "no fetch attempted"
    assert set(requested) == {date(start.year, 7, 27)}, requested
    await coord.async_unload()


async def test_older_day_never_overwrites_newer_sensor_values(
    hass: HomeAssistant,
):
    """A late retry must not drag the sensors back to an earlier day.

    The meter sensors are TOTAL_INCREASING: a decreasing value reads as a
    meter swap to Home Assistant and would be booked as consumption in the
    long-term statistics. Reachable via a manual refresh that publishes the
    newer day while a retry chain is still pinned to the older one.
    """
    yesterday = dt_util.now().date() - timedelta(days=1)
    day_before = yesterday - timedelta(days=1)
    stub = _FetchStub(result=_daily_data(day_before))
    coord = _fetch_coordinator(hass, stub)

    # Sensors already hold the newer day (e.g. from a manual refresh).
    newer = {SENSOR_DATE: yesterday.isoformat(), "daily_consumption_total": 9.9}
    coord.async_set_updated_data(dict(newer))

    await coord._async_do_daily_fetch(day_before)

    assert stub.calls == 0, "the gateway should not even be contacted"
    assert coord.data == newer


async def test_superseded_retry_is_not_logged_as_success(
    hass: HomeAssistant, caplog
):
    """A skipped retry must not claim it fetched anything.

    The backwards guard returns without raising, so the retry chain used to
    take the success path and log "succeeded on retry N" for a day it never
    fetched — misleading exactly when someone is diagnosing a gap.
    """
    yesterday = dt_util.now().date() - timedelta(days=1)
    day_before = yesterday - timedelta(days=1)
    coord = _fetch_coordinator(hass, _FetchStub(result=_daily_data(day_before)))
    coord.async_set_updated_data({SENSOR_DATE: yesterday.isoformat()})
    coord._retry_attempt = 3  # as if a chain had been running

    caplog.clear()
    await coord._run_fetch_with_retry(day_before)

    assert "succeeded on retry" not in caplog.text
    assert "nothing left to fetch" in caplog.text
    assert coord._retry_attempt == 0


# --- Visibility of a failing fetch (v3.3.0) --------------------------------
# Three layers, deliberately on two surfaces: repair issues for anything that
# can still heal, a persistent notification for the days that cannot.

_NOTIFY = "custom_components.smgw_han.coordinator.persistent_notification"


async def test_first_failure_raises_a_retrying_issue(hass: HomeAssistant):
    """The very first failed attempt is already visible, not just the last."""
    coord = _fetch_coordinator(
        hass, _FetchStub(exc=SmgwConnectionError("gateway down"))
    )

    with patch(
        "custom_components.smgw_han.coordinator.async_call_later",
        lambda _h, _d, _a: (lambda: None),
    ):
        await coord._handle_daily_fetch(dt_util.now())

    issue = ir.async_get(hass).async_get_issue(DOMAIN, coord._fetch_issue_id)
    assert issue is not None
    assert issue.translation_key == ISSUE_FETCH_RETRYING
    # The text has to promise that the integration keeps going.
    assert issue.translation_placeholders["attempt"] == "1"
    assert issue.translation_placeholders["minutes"] == str(
        RETRY_DELAYS_MINUTES[0]
    )
    await coord.async_unload()


async def test_giving_up_replaces_it_with_a_final_issue(hass: HomeAssistant):
    """Same issue_id: the entry updates in place instead of stacking."""
    coord = _fetch_coordinator(
        hass, _FetchStub(exc=SmgwConnectionError("still down"))
    )
    clock = {"now": dt_util.now().replace(hour=0, minute=15, second=0)}

    def _capture(_hass, delay, _action):
        clock["now"] += timedelta(seconds=delay)
        return lambda: None

    with (
        patch(
            "custom_components.smgw_han.coordinator.async_call_later", _capture
        ),
        patch(
            "custom_components.smgw_han.coordinator.dt_util.now",
            lambda: clock["now"],
        ),
    ):
        await coord._handle_daily_fetch(clock["now"])
        for _ in range(50):
            if coord._retry_attempt == 0:
                break
            await coord._run_fetch_with_retry(_target(coord))

    reg = ir.async_get(hass)
    issue = reg.async_get_issue(DOMAIN, coord._fetch_issue_id)
    assert issue is not None
    assert issue.translation_key == ISSUE_FETCH_FAILED
    # Same id as the retrying notice above: the registry is keyed by
    # (domain, issue_id), so this is the SAME entry with new text rather
    # than a second one stacked on top.
    assert coord._fetch_issue_id == fetch_issue_id(coord.config_entry.entry_id)
    await coord.async_unload()


async def test_successful_fetch_clears_the_fetch_issue(hass: HomeAssistant):
    yesterday = dt_util.now().date() - timedelta(days=1)
    coord = _fetch_coordinator(
        hass, _FetchStub(result=_daily_data(yesterday))
    )
    coord._raise_fetch_issue(
        ISSUE_FETCH_FAILED, {"date": "x", "attempts": "3", "error": "y"}
    )

    await coord._async_do_daily_fetch()

    reg = ir.async_get(hass)
    assert reg.async_get_issue(DOMAIN, coord._fetch_issue_id) is None


async def test_no_data_clears_the_fetch_issue(hass: HomeAssistant):
    """The gateway answered, so a pending connection notice is stale."""
    coord = _fetch_coordinator(hass, _FetchStub(exc=SmgwNoDataError("empty")))
    coord.async_set_updated_data({SENSOR_DATE: "2000-01-01"})
    coord._raise_fetch_issue(
        ISSUE_FETCH_RETRYING,
        {"date": "x", "attempt": "1", "minutes": "15", "error": "y"},
    )

    await coord._async_do_daily_fetch()

    reg = ir.async_get(hass)
    assert reg.async_get_issue(DOMAIN, coord._fetch_issue_id) is None
    # ... but the no-data issue itself is raised.
    assert reg.async_get_issue(DOMAIN, coord._no_data_issue_id) is not None


async def test_one_missed_day_does_not_notify(hass: HomeAssistant):
    """Below the threshold the repair issues already cover the case."""
    coord = _fetch_coordinator(hass, _FetchStub(result=None))
    yesterday = dt_util.now().date() - timedelta(days=1)
    coord.async_set_updated_data(
        {SENSOR_DATE: (yesterday - timedelta(days=1)).isoformat()}
    )

    with patch(_NOTIFY) as pn:
        await coord._async_check_data_gap()

    assert not pn.async_create.called


async def test_two_missed_days_notify_with_the_gap_spelled_out(
    hass: HomeAssistant,
):
    coord = _fetch_coordinator(hass, _FetchStub(result=None))
    yesterday = dt_util.now().date() - timedelta(days=1)
    last_good = yesterday - timedelta(days=STALE_DAYS_THRESHOLD)
    coord.async_set_updated_data({SENSOR_DATE: last_good.isoformat()})

    with patch(_NOTIFY) as pn:
        await coord._async_check_data_gap()

    assert pn.async_create.called
    message = pn.async_create.call_args.args[1]
    kwargs = pn.async_create.call_args.kwargs
    # Named days, not a vague 'something is wrong'.
    assert (last_good + timedelta(days=1)).isoformat() in message
    assert yesterday.isoformat() in message
    assert kwargs["notification_id"] == coord._data_gap_notification_id


async def test_gap_notification_survives_a_successful_fetch(
    hass: HomeAssistant,
):
    """The skipped days never come back, so the notice must not vanish.

    A repair issue would clear itself here - that is exactly why the
    staleness warning is a persistent notification instead.
    """
    yesterday = dt_util.now().date() - timedelta(days=1)
    coord = _fetch_coordinator(
        hass, _FetchStub(result=_daily_data(yesterday))
    )
    coord.async_set_updated_data(
        {SENSOR_DATE: (yesterday - timedelta(days=4)).isoformat()}
    )

    with patch(_NOTIFY) as pn:
        await coord._async_check_data_gap()
        assert pn.async_create.called
        await coord._async_do_daily_fetch()
        await coord._async_check_data_gap()
        # Nothing ever dismisses it on the way back to healthy.
        assert not pn.async_dismiss.called


async def test_remove_entry_dismisses_the_gap_notification(
    hass: HomeAssistant,
):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_METER_ID: "M"})
    entry.add_to_hass(hass)

    with patch(
        "custom_components.smgw_han.persistent_notification"
    ) as pn:
        await async_remove_entry(hass, entry)

    assert pn.async_dismiss.call_args.args[1] == data_gap_notification_id(
        entry.entry_id
    )


async def test_startup_failure_starts_the_retry_chain(
    hass: HomeAssistant, hass_storage: dict
):
    """A missed nightly slot is recovered during the day, not at midnight.

    The startup fetch only runs when a day is genuinely missing, so there is
    always something real to recover here. It used to just log and wait for
    the next scheduled run - up to 24 hours of silence.
    """
    # Fixed midday clock: at 12:00 the next scheduled fetch (00:15) is far
    # enough away that the chain schedules instead of giving up at once.
    fixed = dt_util.now().replace(hour=12, minute=0, second=0, microsecond=0)
    stale_day = (fixed.date() - timedelta(days=3)).isoformat()
    stub = _FetchStub(exc=SmgwConnectionError("gateway down"))
    coord = _coordinator_with_store(
        hass, hass_storage, stub, NEW_ZONES, _stored_day(NEW_ZONES, stale_day)
    )

    with (
        patch(
            "custom_components.smgw_han.coordinator.async_call_later",
            lambda _h, _d, _a: (lambda: None),
        ),
        patch(
            "custom_components.smgw_han.coordinator.dt_util.now",
            lambda: fixed,
        ),
    ):
        await coord.async_setup()

    assert coord._retry_attempt == 1
    issue = ir.async_get(hass).async_get_issue(DOMAIN, coord._fetch_issue_id)
    assert issue is not None
    assert issue.translation_key == ISSUE_FETCH_RETRYING
    # Cached values stay put while the chain runs.
    assert coord.data[SENSOR_DATE] == stale_day
    await coord.async_unload()


async def test_dates_are_written_the_way_the_reader_expects(
    hass: HomeAssistant,
):
    """ISO dates from the store must not reach a German reader raw.

    Repair and notification texts are substituted server side, so nothing
    downstream would localize them.
    """
    coord = _fetch_coordinator(hass, _FetchStub(result=None))

    hass.config.language = "de"
    assert coord._fmt_date(date(2026, 9, 9)) == "09.09.2026"
    assert coord._fmt_date("2026-09-09") == "09.09.2026"

    hass.config.language = "en"
    assert coord._fmt_date(date(2026, 9, 9)) == "2026-09-09"

    # Junk is passed through rather than swallowed or crashing a notice.
    assert coord._fmt_date("not-a-date") == "not-a-date"
    assert coord._fmt_date(None) == "—"


async def test_issue_placeholders_carry_the_localized_date(
    hass: HomeAssistant,
):
    """End to end: the formatter is actually wired into the texts."""
    hass.config.language = "de"
    coord = _fetch_coordinator(
        hass, _FetchStub(exc=SmgwConnectionError("gateway down"))
    )
    fixed = dt_util.now().replace(hour=12, minute=0, second=0, microsecond=0)

    with (
        patch(
            "custom_components.smgw_han.coordinator.async_call_later",
            lambda _h, _d, _a: (lambda: None),
        ),
        patch(
            "custom_components.smgw_han.coordinator.dt_util.now",
            lambda: fixed,
        ),
    ):
        await coord._handle_daily_fetch(fixed)

    issue = ir.async_get(hass).async_get_issue(DOMAIN, coord._fetch_issue_id)
    expected = (fixed.date() - timedelta(days=1)).strftime("%d.%m.%Y")
    assert issue.translation_placeholders["date"] == expected
    await coord.async_unload()


# ----------------------------------------------------------------------
# Scheduled tariff-zone changes (zone_schedule.py)
# ----------------------------------------------------------------------

M3_2026 = [
    {"time": "00:00", "name": "NT"},
    {"time": "05:45", "name": "ST"},
    {"time": "17:00", "name": "HT"},
    {"time": "19:30", "name": "ST"},
    {"time": "23:45", "name": "NT"},
]
M3_2027 = [
    {"time": "00:00", "name": "NT"},
    {"time": "06:00", "name": "ST"},
    {"time": "16:30", "name": "HT"},
    {"time": "20:00", "name": "ST"},
    {"time": "23:30", "name": "NT"},
]
SCHEDULE_2027 = [
    {"valid_from": None, "zones": M3_2026},
    {"valid_from": "2027-01-01", "zones": M3_2027},
]


class _ZoneCapturingStub(_FetchStub):
    """Fetch stub that remembers the zones it was called with."""

    def __init__(self, result: DailyData) -> None:
        super().__init__(result=result)
        self.zones = None

    async def async_fetch_daily_data(
        self, target_date, zones=None, target_meter_id=None,
        known_registers=frozenset(),
    ):
        self.zones = zones
        return await super().async_fetch_daily_data(
            target_date, zones, target_meter_id, known_registers
        )


async def _scheduled_coordinator(
    hass: HomeAssistant,
    stub,
    *,
    active_zones: list[dict[str, str]],
    schedule: list[dict] | None = SCHEDULE_2027,
) -> SmgwCoordinator:
    # Every assertion here is about a CALENDAR date, and the schedule resolves
    # in local time. The test harness defaults to US/Pacific, where a frozen
    # UTC midnight is still the previous day — which silently shifts "which
    # day is yesterday" and made one of these tests pass for the wrong reason.
    await hass.config.async_set_time_zone("Europe/Berlin")
    data = {CONF_METER_ID: "M", CONF_TARIFF_ZONES: active_zones}
    if schedule is not None:
        data[CONF_ZONE_SCHEDULE] = schedule
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.add_to_hass(hass)
    return SmgwCoordinator(hass, entry, stub)


async def test_old_day_is_split_by_the_old_zones(hass: HomeAssistant):
    """The case the whole feature exists for.

    On 1 January the new layout is already active, but the nightly run that
    morning fetches 31 December — a day that was billed by LAST year's
    windows. Splitting it by the new ones would silently misreport it.
    """
    stub = _ZoneCapturingStub(_daily_data(date(2026, 12, 31)))
    coordinator = await _scheduled_coordinator(
        hass, stub, active_zones=M3_2027
    )
    with freeze_time("2027-01-01 00:15:00"):
        await coordinator._async_do_daily_fetch()

    assert stub.calls == 1
    assert [name for _t, name in stub.zones] == ["NT", "ST", "HT", "ST", "NT"]
    # 05:45 / 19:30 are the 2026 boundaries; the 2027 layout has 06:00 / 20:00.
    assert [t.strftime("%H:%M") for t, _name in stub.zones] == [
        "00:00",
        "05:45",
        "17:00",
        "19:30",
        "23:45",
    ]


async def test_new_day_is_split_by_the_new_zones(hass: HomeAssistant):
    stub = _ZoneCapturingStub(_daily_data(date(2027, 1, 1)))
    coordinator = await _scheduled_coordinator(
        hass, stub, active_zones=M3_2027
    )
    with freeze_time("2027-01-02 00:15:00"):
        await coordinator._async_do_daily_fetch()

    assert [t.strftime("%H:%M") for t, _name in stub.zones] == [
        "00:00",
        "06:00",
        "16:30",
        "20:00",
        "23:30",
    ]


async def test_due_change_is_promoted_into_the_entry(hass: HomeAssistant):
    """Covers Home Assistant being down over the turn of the year."""
    stub = _FetchStub(result=_daily_data(date(2027, 1, 4)))
    coordinator = await _scheduled_coordinator(
        hass, stub, active_zones=M3_2026
    )
    with freeze_time("2027-01-05 09:00:00"):
        changed = coordinator._promote_due_zone_change()

    assert changed is True
    assert coordinator.config_entry.data[CONF_TARIFF_ZONES] == M3_2027
    # The schedule itself is kept — old days still need the old layout.
    assert coordinator.config_entry.data[CONF_ZONE_SCHEDULE] == SCHEDULE_2027


async def test_promotion_is_a_noop_before_the_date(hass: HomeAssistant):
    stub = _FetchStub(result=_daily_data(date(2026, 12, 30)))
    coordinator = await _scheduled_coordinator(
        hass, stub, active_zones=M3_2026
    )
    with freeze_time("2026-12-31 09:00:00"):
        assert coordinator._promote_due_zone_change() is False
    assert coordinator.config_entry.data[CONF_TARIFF_ZONES] == M3_2026


async def test_promotion_is_a_noop_without_a_schedule(hass: HomeAssistant):
    stub = _FetchStub(result=_daily_data(date(2026, 12, 30)))
    coordinator = await _scheduled_coordinator(
        hass, stub, active_zones=M3_2026, schedule=None
    )
    with freeze_time("2027-06-01 09:00:00"):
        assert coordinator._promote_due_zone_change() is False


async def test_switch_timer_is_armed_and_released(hass: HomeAssistant):
    """A stray timer on a discarded coordinator is the leak class that bit
    the 00:15 listener before v3.0.0-beta.3 — this one unloads with it."""
    stub = _FetchStub(result=_daily_data(date(2026, 12, 30)))
    coordinator = await _scheduled_coordinator(
        hass, stub, active_zones=M3_2026
    )
    with freeze_time("2026-12-01 09:00:00"):
        coordinator._schedule_zone_switch()
    assert coordinator._unsub_zone_switch is not None

    await coordinator.async_unload()
    assert coordinator._unsub_zone_switch is None


async def test_no_timer_without_a_pending_change(hass: HomeAssistant):
    stub = _FetchStub(result=_daily_data(date(2027, 6, 1)))
    coordinator = await _scheduled_coordinator(
        hass, stub, active_zones=M3_2027
    )
    # The change is in the past, so there is nothing left to wait for.
    with freeze_time("2027-06-02 09:00:00"):
        coordinator._schedule_zone_switch()
    assert coordinator._unsub_zone_switch is None


async def test_switch_promotes_and_reloads_the_entry(hass: HomeAssistant):
    """Firing at midnight rebuilds the sensor set for the new zone names."""
    stub = _FetchStub(result=_daily_data(date(2026, 12, 31)))
    coordinator = await _scheduled_coordinator(
        hass, stub, active_zones=M3_2026
    )
    with (
        freeze_time("2027-01-01 00:00:00"),
        patch.object(
            hass.config_entries, "async_reload", new_callable=AsyncMock
        ) as reload,
    ):
        coordinator._handle_zone_switch(dt_util.now())
        await hass.async_block_till_done()

    assert coordinator.config_entry.data[CONF_TARIFF_ZONES] == M3_2027
    reload.assert_called_once_with(coordinator.config_entry.entry_id)


CLEANUP = "custom_components.smgw_han.coordinator.async_remove_expired_exports"


async def test_daily_fetch_cleans_up_expired_exports(hass: HomeAssistant):
    """The scheduled daily run is when old export files are removed."""
    yesterday = dt_util.now().date() - timedelta(days=1)
    coord = _fetch_coordinator(
        hass, _FetchStub(result=_daily_data(yesterday))
    )

    with patch(CLEANUP, AsyncMock()) as cleanup:
        await coord._handle_daily_fetch(dt_util.now())

    cleanup.assert_awaited_once_with(hass)
    await coord.async_unload()


async def test_cleanup_runs_even_when_the_fetch_fails(hass: HomeAssistant):
    """A gateway outage is no reason to keep yesterday's exports around."""
    coord = _fetch_coordinator(
        hass, _FetchStub(exc=SmgwConnectionError("down"))
    )

    with patch(CLEANUP, AsyncMock()) as cleanup:
        await coord._handle_daily_fetch(dt_util.now())

    cleanup.assert_awaited_once_with(hass)
    assert coord._unsub_retry is not None  # the retry is still scheduled
    await coord.async_unload()


async def test_retries_do_not_clean_up_again(hass: HomeAssistant):
    """Once a day means once a day — the retry chain adds no extra passes."""
    stub = _FetchStub(exc=SmgwConnectionError("down"))
    coord = _fetch_coordinator(hass, stub)
    target = dt_util.now().date() - timedelta(days=1)

    with patch(CLEANUP, AsyncMock()) as cleanup:
        await coord._handle_daily_fetch(dt_util.now())
        for _ in range(2):
            # Stands in for the retry timer firing: a fired timer is gone, so
            # the pending one is dropped before its callback runs by hand.
            # Otherwise it would outlive the test (Home Assistant's own test
            # package fails a test on such a lingering timer).
            coord._cancel_retry()
            await coord._handle_retry(dt_util.now(), target_date=target)

    assert stub.calls == 3
    assert cleanup.await_count == 1
    await coord.async_unload()


async def test_cleanup_runs_even_after_an_unexpected_error(hass: HomeAssistant):
    """Not only the expected failures: a crash in the fetch skips no cleanup."""
    coord = _fetch_coordinator(hass, _FetchStub(result=None))

    with (
        patch.object(
            coord, "_run_fetch_with_retry", AsyncMock(side_effect=RuntimeError)
        ),
        patch(CLEANUP, AsyncMock()) as cleanup,
        pytest.raises(RuntimeError),
    ):
        await coord._handle_daily_fetch(dt_util.now())

    cleanup.assert_awaited_once_with(hass)
    await coord.async_unload()


@pytest.mark.parametrize(
    ("fetch_time", "start", "moments", "expected_runs"),
    [
        # Spring: 02:30 does not exist, the same minute of 03:00 stands in.
        (
            "02:30:00",
            "2026-03-29T00:00:00+01:00",
            ["2026-03-29T03:30:00+02:00"],
            ["2026-03-29T03:30:00+02:00"],
        ),
        # Ordinary day: only the configured time runs.
        (
            "02:30:00",
            "2026-05-15T00:00:00+02:00",
            ["2026-05-15T02:30:00+02:00", "2026-05-15T03:30:00+02:00"],
            ["2026-05-15T02:30:00+02:00"],
        ),
        # Autumn: both passes trigger as before, the stand-in does not.
        (
            "02:30:00",
            "2026-10-25T00:00:00+02:00",
            [
                "2026-10-25T02:30:00+02:00",
                "2026-10-25T02:30:00+01:00",
                "2026-10-25T03:30:00+01:00",
            ],
            ["2026-10-25T02:30:00+02:00", "2026-10-25T02:30:00+01:00"],
        ),
        # Any other fetch time is untouched, also on the change day.
        (
            "00:15:00",
            "2026-03-29T00:00:00+01:00",
            ["2026-03-29T00:15:00+01:00", "2026-03-29T03:15:00+02:00"],
            ["2026-03-29T00:15:00+01:00"],
        ),
    ],
)
async def test_fetch_trigger_on_the_clock_change_days(
    hass: HomeAssistant, fetch_time, start, moments, expected_runs
):
    await hass.config.async_set_time_zone("Europe/Berlin")
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_METER_ID: "M", CONF_UPDATE_TIME: fetch_time}
    )
    entry.add_to_hass(hass)
    coord = SmgwCoordinator(hass, entry, _StubClient(SmgwClientError("unused")))
    runs: list[datetime] = []

    async def record(now):
        runs.append(now)

    with (
        patch.object(coord, "_handle_daily_fetch", side_effect=record),
        freeze_time(datetime.fromisoformat(start)) as frozen,
    ):
        coord._schedule_daily_fetch()
        for moment in map(datetime.fromisoformat, moments):
            frozen.move_to(moment)
            async_fire_time_changed(hass, moment)
            await hass.async_block_till_done()
    coord._unsub_time_listener()

    # HA fires a fraction of a second after the full second.
    assert [int(run.timestamp()) for run in runs] == [
        int(datetime.fromisoformat(run).timestamp()) for run in expected_runs
    ]


async def test_firmware_of_the_last_login_shows_on_the_device_page(
    hass: HomeAssistant,
):
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_METER_ID: "M", CONF_INSTANCE_ID: 2}
    )
    entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "smgw_meter2")}
    )
    stub = _StubClient(SmgwConnectionError("down"))
    coord = SmgwCoordinator(hass, entry, stub)

    # Logged in, then the request failed: the firmware is known anyway.
    stub.firmware_version = "00950-34900"
    with pytest.raises(HomeAssistantError):
        await coord.async_download_cms(datetime(2026, 1, 1), datetime(2026, 1, 2))
    assert registry.async_get(device.id).sw_version == "00950-34900"

    # The gateway was updated in between.
    stub.firmware_version = "00951-35000"
    with pytest.raises(HomeAssistantError):
        await coord.async_download_cms(datetime(2026, 1, 1), datetime(2026, 1, 2))
    assert registry.async_get(device.id).sw_version == "00951-35000"

    # After a restart the client has not logged in yet: the device page has
    # the last value, and a contact without login leaves it alone.
    stub.firmware_version = None
    assert coord.firmware_version == "00951-35000"
    with pytest.raises(HomeAssistantError):
        await coord.async_download_cms(datetime(2026, 1, 1), datetime(2026, 1, 2))
    assert registry.async_get(device.id).sw_version == "00951-35000"


async def test_daily_fetch_records_the_firmware(hass: HomeAssistant):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_METER_ID: "M"})
    entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "smgw_meter1")}
    )
    stub = _FetchStub(exc=SmgwNoDataError("no values"))
    stub.firmware_version = "00950-34900"
    coord = SmgwCoordinator(hass, entry, stub)
    # No values for the day, but the login worked and named the firmware.
    assert await coord._async_do_daily_fetch(date(2026, 11, 26)) is False
    assert registry.async_get(device.id).sw_version == "00950-34900"
