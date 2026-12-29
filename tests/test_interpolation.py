"""Missing quarter-hour readings: interpolation, partial days and notices.

The gateway loses the reading of a quarter hour that falls into its own
self-test (every 28 days). All values here are synthetic.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from freezegun import freeze_time
from ha_testing import MockConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from openpyxl import load_workbook

from custom_components.smgw_han import async_remove_entry, coordinator
from custom_components.smgw_han.aggregation import (
    build_daily_summary,
    incomplete_days,
)
from custom_components.smgw_han.const import (
    ATTR_INTERPOLATED_READINGS,
    CONF_DEVICE_NAME,
    CONF_METER_ID,
    CONF_TARIFF_ZONES,
    DATA_INTERPOLATED,
    DOMAIN,
    OBIS_EXPORT,
    OBIS_IMPORT,
    SENSOR_DAILY_CONSUMPTION_TOTAL,
    SENSOR_DAILY_FEEDIN_TOTAL,
    SENSOR_DATE,
    SENSOR_METER_CONSUMPTION_PREV_DAY_CLOSE,
    SENSOR_METER_FEEDIN_PREV_DAY_CLOSE,
)
from custom_components.smgw_han.coordinator import (
    SmgwCoordinator,
    reading_gap_notification_id,
)
from custom_components.smgw_han.export_files import write_readings_csv, write_xlsx
from custom_components.smgw_han.sensor import SENSOR_DESCRIPTIONS, SmgwSensor
from custom_components.smgw_han.smgw_client import (
    INTERPOLATION_MAX_MISSING,
    InterpolatedReading,
    MeterReading,
    MissingReading,
    SmgwAuthError,
    SmgwClient,
    SmgwDayNotClosedError,
    SmgwNoDataError,
    interpolate_reading,
    missing_reading,
    resolve_boundary,
)

DAY = date(2026, 12, 26)
MIDNIGHT = datetime(2026, 12, 26, 0, 0, 1)
STEP = timedelta(minutes=15)
ZONES = [
    (time(0, 0), "NT"),
    (time(5, 45), "ST"),
    (time(17, 0), "HT"),
    (time(19, 30), "ST"),
    (time(23, 45), "NT"),
]
ZONES_CONFIG = [{"time": f"{t:%H:%M}", "name": name} for t, name in ZONES]
AT_17 = datetime(2026, 12, 26, 17, 0, 1)
CLOSING = MIDNIGHT + timedelta(days=1)
PACKAGE = Path(coordinator.__file__).parent


@pytest.fixture(autouse=True)
def _enable(enable_custom_integrations):
    yield


def _mr(ts: datetime, value: float, obis=OBIS_IMPORT, quality="valid"):
    return MeterReading(ts, obis, value, "kWh", quality)


def _value(ts: datetime) -> float:
    """Synthetic register: 0.1 kWh per quarter hour, 0.3 kWh from 17:00 on."""
    steps = round((ts - MIDNIGHT) / STEP)
    evening = max(0, round((ts - AT_17) / STEP))
    return round(1000 + 0.1 * steps + 0.2 * evening, 4)


def _readings(
    start: datetime, end: datetime, *, without=(), obis=(OBIS_IMPORT, OBIS_EXPORT)
) -> list[MeterReading]:
    """Both registers on the 15-minute grid, minus the times in ``without``."""
    result = []
    ts = start
    while ts <= end:
        if ts not in without:
            if OBIS_IMPORT in obis:
                result.append(_mr(ts, _value(ts)))
            if OBIS_EXPORT in obis:
                steps = round((ts - MIDNIGHT) / STEP)
                result.append(_mr(ts, round(500 + 0.02 * steps, 4), OBIS_EXPORT))
        ts += STEP
    return result


def _with_placeholders(readings, moments) -> list[MeterReading]:
    """The gateway's other way to report a lost quarter hour.

    It repeats the previous reading at second :00 with the status "not
    present" instead of leaving the quarter hour out.
    """
    result: list[MeterReading] = []
    last: dict[str, float] = {}
    for r in readings:
        if r.timestamp in moments:
            r = _mr(
                r.timestamp.replace(second=0), last[r.obis_code], r.obis_code,
                "not_present",
            )
        else:
            last[r.obis_code] = r.value
        result.append(r)
    return result


def _gap(first: datetime, count: int) -> list[datetime]:
    return [first + i * STEP for i in range(count)]


def _client() -> SmgwClient:
    return SmgwClient("https://smgw.local/cgi-bin/hanservice.cgi", "user", "pw")


def _process(readings, day=DAY, zones=ZONES, **kwargs):
    return _client()._process_readings(day, readings, zones, **kwargs)


# --- interpolate_reading -----------------------------------------------------


def test_a_single_missing_reading_lies_halfway():
    before, after = _mr(AT_17 - STEP, 100.0), _mr(AT_17 + STEP, 100.5)
    result = interpolate_reading([before, after], AT_17)
    assert result.value == 100.25
    assert result.max_deviation == 0.25
    assert result.timestamp == AT_17
    assert result.quality == "interpolated"
    assert (result.before, result.after) == (before, after)


def test_the_share_follows_the_time_and_the_deviation_the_longer_side():
    # Three missing, the target is the first of them.
    result = interpolate_reading(
        [_mr(AT_17 - STEP, 100.0), _mr(AT_17 + 3 * STEP, 102.0)], AT_17
    )
    assert result.value == 100.5
    assert result.max_deviation == 1.5


@pytest.mark.parametrize(
    ("missing", "bridged"),
    [(1, True), (INTERPOLATION_MAX_MISSING, True),
     (INTERPOLATION_MAX_MISSING + 1, False)],
)
def test_at_most_seven_readings_in_a_row_are_bridged(missing, bridged):
    readings = [_mr(AT_17 - STEP, 100.0), _mr(AT_17 + missing * STEP, 101.0)]
    assert (interpolate_reading(readings, AT_17) is not None) is bridged


@pytest.mark.parametrize(
    "readings",
    [
        [],
        [_mr(AT_17 - STEP, 100.0)],
        [_mr(AT_17 + STEP, 100.0)],
        # A register that runs backwards is a swapped meter.
        [_mr(AT_17 - STEP, 100.0), _mr(AT_17 + STEP, 3.0)],
    ],
)
def test_without_two_fitting_neighbours_nothing_is_invented(readings):
    assert interpolate_reading(readings, AT_17) is None


@pytest.mark.parametrize("quality", ["invalid", "not_present"])
def test_an_unreliable_neighbour_is_skipped(quality):
    result = interpolate_reading(
        [
            _mr(AT_17 - 2 * STEP, 100.0),
            _mr(AT_17 - STEP, 100.0, quality=quality),
            _mr(AT_17 + STEP, 100.3),
        ],
        AT_17,
    )
    assert result.before.timestamp == AT_17 - 2 * STEP
    assert result.value == 100.2


def test_a_measured_reading_always_wins():
    readings = _readings(AT_17 - STEP, AT_17 + STEP, obis=(OBIS_IMPORT,))
    assert not isinstance(resolve_boundary(readings, AT_17), InterpolatedReading)


def test_the_repeated_autumn_hour_is_never_interpolated():
    # 02:00 occurs twice; a table reading does not say which pass it is.
    before = _mr(datetime(2026, 10, 25, 1, 45, 1), 100.0)
    after = _mr(datetime(2026, 10, 25, 3, 0, 1), 101.0)
    assert interpolate_reading([before, after], datetime(2026, 10, 25, 2, 0, 1)) is None


def test_the_spring_gap_is_bridged_in_real_time():
    # 02:00 does not exist and stands for 03:00; 01:45 -> 03:15 is 30 minutes.
    before = _mr(datetime(2026, 3, 29, 1, 45, 1), 100.0)
    after = _mr(datetime(2026, 3, 29, 3, 15, 1), 101.0)
    result = interpolate_reading([before, after], datetime(2026, 3, 29, 2, 0, 1))
    assert result.timestamp == datetime(2026, 3, 29, 3, 0, 1)
    assert result.value == 100.5


# --- one day -----------------------------------------------------------------


def test_a_missing_switch_reading_keeps_the_day():
    complete = _process(_readings(MIDNIGHT, CLOSING))
    daily = _process(_readings(MIDNIGHT, CLOSING, without=[AT_17]))

    assert daily.daily_import_total == complete.daily_import_total
    assert daily.daily_export_total == complete.daily_export_total
    assert daily.import_boundaries[-1] == complete.import_boundaries[-1]
    # 0.1 kWh before and 0.3 kWh after 17:00: halfway is 0.1 kWh too high.
    assert daily.import_boundaries[2] == pytest.approx(
        complete.import_boundaries[2] + 0.1
    )
    assert sum(daily.zone_totals.values()) == pytest.approx(
        daily.daily_import_total
    )
    # The 17:00 value of the feed-in register is not needed for anything.
    assert [(r.timestamp, r.obis_code) for r in daily.interpolated] == [
        (AT_17, OBIS_IMPORT)
    ]
    assert set(daily.interpolated_zones) == {"ST", "HT"}
    assert daily.missing == []


def test_one_day_ends_where_the_next_one_starts():
    readings = _readings(
        MIDNIGHT, CLOSING + timedelta(days=1), without=[CLOSING]
    )
    today = _process(readings)
    tomorrow = _process(readings, day=DAY + timedelta(days=1))
    assert set(today.interpolated_import) == {len(ZONES)}
    assert set(today.interpolated_export) == {1}
    assert set(tomorrow.interpolated_import) == {0}
    assert today.import_boundaries[-1] == tomorrow.import_boundaries[0]
    assert today.export_next_midnight == tomorrow.export_midnight


def test_a_long_gap_only_costs_the_values_that_need_it():
    gap = _gap(AT_17 - 4 * STEP, 8)
    complete = _process(_readings(MIDNIGHT, CLOSING))
    daily = _process(_readings(MIDNIGHT, CLOSING, without=gap))
    assert daily.zone_totals == {
        "NT": complete.zone_totals["NT"], "ST": None, "HT": None,
    }
    assert daily.import_boundaries[2] is None
    assert daily.daily_import_total == complete.daily_import_total
    assert daily.interpolated == []
    assert daily.missing == [
        MissingReading(OBIS_IMPORT, AT_17, gap[0], gap[-1])
    ]
    assert not daily.missing[0].in_repeated_hour


def test_a_day_without_any_complete_value_is_rejected():
    # Only a stretch between two tariff switches, and no closing reading.
    readings = _readings(
        datetime(2026, 12, 26, 8, 0, 1), datetime(2026, 12, 26, 12, 0, 1)
    )
    with pytest.raises(SmgwNoDataError, match="Import at 00:00 on 2026-12-26"):
        _process(readings)


def test_a_register_running_backwards_across_a_gap_is_rejected():
    readings = [
        r for r in _readings(MIDNIGHT, CLOSING, without=_gap(AT_17 - 4 * STEP, 8))
        if r.obis_code == OBIS_IMPORT
    ]
    for r in readings:
        if r.timestamp > AT_17:
            r.value -= 1000  # new meter
    with pytest.raises(SmgwNoDataError, match="backwards"):
        _process(readings)


# --- placeholders instead of missing readings --------------------------------


@pytest.mark.parametrize(
    "lost",
    [[AT_17], [CLOSING], _gap(AT_17 - 3 * STEP, 7), _gap(AT_17 - 4 * STEP, 8)],
)
def test_a_placeholder_counts_as_a_missing_reading(lost):
    end = CLOSING + STEP
    filled = _process(_with_placeholders(_readings(MIDNIGHT, end), lost))
    left_out = _process(_readings(MIDNIGHT, end, without=lost))
    assert filled.missing == left_out.missing
    assert filled.interpolated == left_out.interpolated
    assert filled.zone_totals == left_out.zone_totals
    assert filled.daily_import_total == left_out.daily_import_total
    assert filled.daily_export_total == left_out.daily_export_total
    assert filled.import_boundaries == left_out.import_boundaries


def test_a_day_of_placeholders_is_no_data():
    # A meter the gateway cannot reach has not consumed 0 kWh.
    readings = _readings(MIDNIGHT, CLOSING)
    frozen = _with_placeholders(readings, {r.timestamp for r in readings[2:]})
    with pytest.raises(SmgwNoDataError):
        _process(frozen)
    with pytest.raises(SmgwNoDataError):
        _process([r for r in frozen if r.quality == "not_present"])


def test_a_register_of_placeholders_is_unknown_not_zero():
    # Known or not: the gateway lists the register, so the meter has it.
    readings = _readings(MIDNIGHT, CLOSING)
    daily = _process(
        [
            _mr(r.timestamp, 500.0, OBIS_EXPORT, "not_present")
            if r.obis_code == OBIS_EXPORT else r
            for r in readings
        ]
    )
    assert daily.daily_export_total is None
    assert daily.export_next_midnight is None
    assert daily.daily_import_total == _process(readings).daily_import_total


# --- fetching ----------------------------------------------------------------


class _Gateway(SmgwClient):
    """Gateway stub that answers showMeterValues from a list of readings."""

    def __init__(self, readings, *, fail_from: int | None = None) -> None:
        super().__init__("https://smgw.local/cgi-bin/hanservice.cgi", "user", "pw")
        self.readings = readings
        self.fail_from = fail_from
        self.ranges: list[tuple[str, str]] = []
        self._gateway_id = "known"

    async def _login(self) -> str:
        return "token"

    async def _logout(self) -> None:
        pass

    async def _navigate_to_meter(self, target_meter_id):
        return "dropdown", "METER"

    async def _get_meter_values_mid(self, mid: str) -> str:
        return "values-mid"

    async def _post(self, data: dict) -> str:
        assert data["action"] == "showMeterValues"
        self.ranges.append((data["from"], data["to"]))
        if self.fail_from is not None and len(self.ranges) > self.fail_from:
            raise SmgwAuthError("session lost")
        start, end = (
            datetime.strptime(data[key], "%Y-%m-%d %H:%M:%S")
            for key in ("from", "to")
        )
        rows = []
        flags = {"valid": 1, "invalid": 2, "not_present": 3}
        for r in self.readings:
            if start <= r.timestamp <= end:
                rows.append(
                    f'<tr id="table_metervalues_line{len(rows) + 1}">'
                    f'<td id="table_metervalues_col_timestamp">{r.timestamp}</td>'
                    f'<td id="table_metervalues_col_obis">{r.obis_code}</td>'
                    f'<td id="table_metervalues_col_wert">{r.value:.4f}</td>'
                    '<td id="table_metervalues_col_einheit">kWh</td>'
                    '<td id="table_metervalues_col_istvalide">'
                    f"{flags[r.quality]}</td></tr>"
                )
        return f'<html><body><table id="metervalue">{"".join(rows)}</table></body></html>'


ALL = (MIDNIGHT - timedelta(days=1), CLOSING + timedelta(days=1))


async def test_an_ordinary_day_needs_one_request():
    gateway = _Gateway(_readings(*ALL, without=[AT_17]))
    daily = await gateway.async_fetch_daily_data(DAY, ZONES)
    assert gateway.ranges == [("2026-12-26 00:00:00", "2026-12-27 00:15:00")]
    assert len(daily.interpolated) == 1


@freeze_time("2026-12-27 12:00:00+01:00")
async def test_a_missing_opening_midnight_asks_for_the_evening_before():
    gateway = _Gateway(_readings(*ALL, without=[MIDNIGHT]))
    daily = await gateway.async_fetch_daily_data(DAY, ZONES)
    assert gateway.ranges[1:] == [("2026-12-25 22:00:00", "2026-12-26 00:00:00")]
    assert daily.import_boundaries[0] == 1000.0
    assert daily.export_midnight == 500.0


@freeze_time("2026-12-27 12:00:00+01:00")
async def test_a_missing_closing_midnight_asks_for_the_morning_after():
    gateway = _Gateway(_readings(*ALL, without=[CLOSING]))
    daily = await gateway.async_fetch_daily_data(DAY, ZONES)
    assert gateway.ranges[1:] == [("2026-12-27 00:15:00", "2026-12-27 01:59:59")]
    assert daily.import_boundaries[-1] == pytest.approx(_value(CLOSING))
    assert daily.export_next_midnight is not None


@freeze_time("2026-12-27 00:30:00+01:00")
async def test_the_request_for_the_morning_after_ends_now():
    # The gateway refuses a range that ends in the future.
    gateway = _Gateway(_readings(*ALL, without=[CLOSING]))
    daily = await gateway.async_fetch_daily_data(DAY, ZONES)
    assert gateway.ranges[1:] == [("2026-12-27 00:15:00", "2026-12-27 00:30:00")]
    assert daily.missing == []


@freeze_time("2026-12-27 12:00:00+01:00")
async def test_a_failed_extra_request_does_not_cost_the_day():
    gateway = _Gateway(_readings(*ALL, without=[MIDNIGHT]), fail_from=1)
    daily = await gateway.async_fetch_daily_data(DAY, ZONES)
    assert daily.daily_import_total is None
    assert daily.zone_totals["ST"] is not None
    assert daily.import_boundaries[-1] == _value(CLOSING)


@pytest.mark.parametrize(
    ("now", "waits"),
    [("2026-12-27 00:15:00+01:00", True), ("2026-12-27 01:59:00+01:00", True),
     ("2026-12-27 02:01:00+01:00", False)],
)
async def test_the_closing_reading_is_awaited_for_two_hours(now, waits):
    gateway = _Gateway(_readings(ALL[0], CLOSING - STEP))
    with freeze_time(now):
        if waits:
            with pytest.raises(SmgwDayNotClosedError):
                await gateway.async_fetch_daily_data(DAY, ZONES)
            return
        daily = await gateway.async_fetch_daily_data(DAY, ZONES)
    assert daily.import_boundaries[-1] is None
    assert daily.zone_totals["HT"] is not None


@freeze_time("2026-12-27 12:00:00+01:00")
@pytest.mark.parametrize("moment", [MIDNIGHT, CLOSING])
async def test_a_midnight_placeholder_asks_for_its_neighbours(moment):
    readings = _readings(*ALL)
    gateway = _Gateway(_with_placeholders(readings, [moment]))
    daily = await gateway.async_fetch_daily_data(DAY, ZONES)
    left_out = _Gateway(_readings(*ALL, without=[moment]))
    expected = await left_out.async_fetch_daily_data(DAY, ZONES)
    assert gateway.ranges == left_out.ranges
    assert len(gateway.ranges) == 2
    assert daily.interpolated == expected.interpolated
    assert daily.daily_import_total == expected.daily_import_total
    assert daily.daily_import_total is not None


async def test_a_closing_placeholder_is_no_closing_reading():
    readings = _with_placeholders(_readings(ALL[0], CLOSING), [CLOSING])
    with freeze_time("2026-12-27 00:15:00+01:00"):
        with pytest.raises(SmgwDayNotClosedError):
            await _Gateway(readings).async_fetch_daily_data(DAY, ZONES)
    # A quarter of an hour later the next reading is there.
    readings += _readings(CLOSING + STEP, CLOSING + STEP)
    with freeze_time("2026-12-27 00:30:00+01:00"):
        daily = await _Gateway(readings).async_fetch_daily_data(DAY, ZONES)
    assert daily.import_boundaries[-1] == pytest.approx(_value(CLOSING))


# --- coordinator, notice, sensor ---------------------------------------------


class _Client:
    firmware_version = None
    gateway_id = None

    def __init__(self, result) -> None:
        self.result = result

    async def async_fetch_daily_data(self, *_args, **_kwargs):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    async def close(self) -> None:
        pass


def _coordinator(hass: HomeAssistant, result) -> SmgwCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_METER_ID: "METER",
            CONF_DEVICE_NAME: "Zweitauswertung",
            CONF_TARIFF_ZONES: ZONES_CONFIG,
        },
    )
    entry.add_to_hass(hass)
    return SmgwCoordinator(hass, entry, _Client(result))


async def _fetch(coord: SmgwCoordinator, day=DAY):
    """Run the fetch; returns the calls that created a notification."""
    with patch.object(coordinator, "persistent_notification") as pn:
        assert await coord._async_do_daily_fetch(day) is True
    return pn.async_create.call_args_list


async def test_an_ordinary_day_leaves_no_trace(hass: HomeAssistant):
    coord = _coordinator(hass, _process(_readings(MIDNIGHT, CLOSING)))
    assert await _fetch(coord) == []
    assert DATA_INTERPOLATED not in coord.data


async def test_the_values_that_depend_on_it_are_marked(hass: HomeAssistant):
    coord = _coordinator(
        hass, _process(_readings(MIDNIGHT, CLOSING, without=[AT_17]))
    )
    await _fetch(coord)
    times = ["2026-12-26 17:00"]
    # Slots: 1 = NT, 2 = ST, 3 = HT; the second switch is 17:00.
    assert coord.data[DATA_INTERPOLATED] == {
        "daily_consumption_slot_2": times,
        "daily_consumption_slot_3": times,
        "meter_consumption_switch_2": times,
    }

    entry = coord.config_entry
    sensors = {
        d.data_key: SmgwSensor(coord, d, entry) for d in SENSOR_DESCRIPTIONS
    }
    assert sensors[SENSOR_DAILY_CONSUMPTION_TOTAL].extra_state_attributes is None

    coord.data[DATA_INTERPOLATED] = {SENSOR_DAILY_CONSUMPTION_TOTAL: times}
    assert sensors[SENSOR_DAILY_CONSUMPTION_TOTAL].extra_state_attributes == {
        ATTR_INTERPOLATED_READINGS: times
    }
    # A value that is withheld is not an estimate.
    coord.data[SENSOR_DAILY_CONSUMPTION_TOTAL] = None
    assert sensors[SENSOR_DAILY_CONSUMPTION_TOTAL].extra_state_attributes is None


async def test_a_missing_midnight_marks_totals_and_closing_readings(
    hass: HomeAssistant,
):
    coord = _coordinator(
        hass, _process(_readings(MIDNIGHT, CLOSING + STEP, without=[CLOSING]))
    )
    await _fetch(coord)
    assert set(coord.data[DATA_INTERPOLATED]) == {
        SENSOR_DAILY_CONSUMPTION_TOTAL,
        SENSOR_DAILY_FEEDIN_TOTAL,
        SENSOR_METER_CONSUMPTION_PREV_DAY_CLOSE,
        SENSOR_METER_FEEDIN_PREV_DAY_CLOSE,
        "daily_consumption_slot_1",
    }


async def test_the_notice_names_everything_in_german(hass: HomeAssistant):
    hass.config.language = "de"
    coord = _coordinator(
        hass, _process(_readings(MIDNIGHT, CLOSING, without=[AT_17]))
    )
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, "smgw_han_daily_consumption_slot_3",
        config_entry=coord.config_entry, original_name="Tagesverbrauch HT",
    )
    with patch.object(
        coordinator, "device_slug", lambda _instance: "smgw_han"
    ):
        (call,) = await _fetch(coord)
    assert call.kwargs["title"] == (
        "Zweitauswertung: 1 fehlender Zählerstand interpoliert (26.12.2026)"
    )
    # Registered name where there is one, zone name otherwise.
    assert call.args[1] == (
        "Das **SMGW** hat einen benötigten Zählerstand nicht aufgezeichnet. Die "
        "**Sensoren** sind trotzdem vollständig, weil er interpoliert werden "
        "konnte:\n\n"
        "- 17:00 Uhr, Verbrauch (1.8.0): 1006,9000 kWh, höchstens 0,2000 kWh "
        "daneben\n\n"
        "Damit berechnet: ST, Tagesverbrauch HT, meter_consumption_switch_2.\n\n"
        "Das ist fachlich zulässig: Das VDE-FNN-Regelwerk zur Ersatzwertbildung "
        "(Dezember 2026) erlaubt die Interpolation bei bis zu 7 fehlenden "
        "Zählerständen in Folge.\n\n"
        "Mögliche Ursache: ein Selbsttest (etwa alle 28 Tage) oder ein anderer "
        "temporärer Ausfall des SMGW zu genau dem Zeitpunkt der "
        "Messwerterhebung."
    )
    assert call.kwargs["notification_id"] == reading_gap_notification_id(
        coord.config_entry.entry_id, DAY
    )


async def _german_notice(hass: HomeAssistant, daily) -> tuple[str, str]:
    hass.config.language = "de"
    (call,) = await _fetch(_coordinator(hass, daily))
    return call.kwargs["title"], call.args[1]


async def test_a_missing_midnight_counts_both_registers(hass: HomeAssistant):
    title, message = await _german_notice(
        hass, _process(_readings(MIDNIGHT, CLOSING + STEP, without=[CLOSING]))
    )
    assert "2 fehlende Zählerstände interpoliert" in title
    assert "hat 2 benötigte Zählerstände nicht aufgezeichnet" in message
    assert "- 24:00 Uhr, Verbrauch (1.8.0): " in message
    assert "- 24:00 Uhr, Einspeisung (2.8.0): " in message


async def test_a_long_gap_has_its_own_notice(hass: HomeAssistant):
    start = datetime(2026, 12, 26, 15, 30, 1)
    title, message = await _german_notice(
        hass, _process(_readings(MIDNIGHT, CLOSING, without=_gap(start, 11)))
    )
    assert title == (
        "Zweitauswertung: Zählerstände fehlen, Sensoren unvollständig (26.12.2026)"
    )
    assert message == (
        "Das **SMGW** hat von 15:30 bis 18:00 Uhr keine Zählerstände "
        "aufgezeichnet. Die **Sensoren** sind deshalb unvollständig.\n\n"
        "Unbekannt: ST, HT, meter_consumption_switch_2.\n\n"
        "Interpoliert wird hier nicht mehr: Das VDE-FNN-Regelwerk zur "
        "Ersatzwertbildung (Dezember 2026) lässt das nur bei höchstens 7 "
        "fehlenden Zählerständen in Folge zu. Für größere Lücken sieht es grobe "
        "Schätzungen aus Durchschnittswerten vor, auf die die Integration "
        "verzichtet."
    )


async def test_both_kinds_of_gap_on_one_day(hass: HomeAssistant):
    morning = datetime(2026, 12, 26, 5, 45, 1)
    title, message = await _german_notice(
        hass,
        _process(
            _readings(
                MIDNIGHT, CLOSING, without=[morning, *_gap(AT_17 - 4 * STEP, 8)]
            )
        ),
    )
    assert "unvollständig" in title
    assert "An diesem Tag außerdem interpoliert:\n\n- 05:45 Uhr, " in message
    # ST depends on both gaps and is unknown, so it is not listed as estimated.
    assert message.endswith(
        "Damit berechnet: NT, meter_consumption_switch_1."
    )


@pytest.mark.parametrize(
    ("first", "last", "text"),
    [
        (None, datetime(2026, 12, 26, 4, 45, 1), "bis 04:45 Uhr"),
        (datetime(2026, 12, 26, 15, 30, 1), None, "ab 15:30 Uhr"),
        (None, None, "den ganzen Tag"),
        (AT_17, AT_17, "um 17:00 Uhr"),
        (datetime(2026, 12, 26, 22, 0, 1), datetime(2026, 12, 27, 3, 0, 1),
         "von 22:00 bis 27.12.2026, 03:00 Uhr"),
        (datetime(2026, 12, 26, 22, 0, 1), CLOSING, "von 22:00 bis 24:00 Uhr"),
    ],
)
async def test_the_gap_is_described_by_what_is_known(
    hass: HomeAssistant, first, last, text
):
    daily = _process(
        _readings(MIDNIGHT, CLOSING, without=_gap(AT_17 - 4 * STEP, 8))
    )
    daily.missing = [MissingReading(OBIS_IMPORT, AT_17, first, last)]
    _title, message = await _german_notice(hass, daily)
    assert f"hat {text} keine Zählerstände" in message


async def test_the_repeated_hour_gets_its_own_reason(hass: HomeAssistant):
    daily = _process(
        _readings(MIDNIGHT, CLOSING, without=_gap(AT_17 - 4 * STEP, 8))
    )
    two = datetime(2026, 10, 25, 2, 0, 1)
    daily.date = two.date()
    daily.missing = [missing_reading([], OBIS_IMPORT, two)]
    _title, message = await _german_notice(hass, daily)
    assert "um 02:00 Uhr" in message
    assert "doppelten Stunde der Zeitumstellung" in message
    assert "VDE" not in message


async def test_the_notice_works_without_translations(hass: HomeAssistant):
    gap = _gap(AT_17 - 4 * STEP, 8)
    coord = _coordinator(
        hass, _process(_readings(MIDNIGHT, CLOSING, without=gap))
    )

    async def _none(_category):
        return {}

    with patch.object(coord, "_async_strings", _none):
        (call,) = await _fetch(coord)
    message = call.args[1]
    assert message.startswith(
        "The **gateway** recorded no readings from 16:00 to 17:45."
    )
    assert "Unknown: ST, HT, meter_consumption_switch_2." in message
    assert "up to 7 missing readings in a row" in message


@pytest.mark.parametrize(
    ("gone", "left", "name"),
    [
        (OBIS_EXPORT, OBIS_IMPORT, "Einspeisung (2.8.0)"),
        (OBIS_IMPORT, OBIS_EXPORT, "Verbrauch (1.8.0)"),
    ],
)
async def test_a_register_gone_for_good_is_announced_once(
    hass: HomeAssistant, gone, left, name
):
    def _without(day):
        start = datetime.combine(day, time(0, 0, 1))
        return _process(
            _readings(start, start + timedelta(days=1), obis=(left,)),
            day=day, known_registers=frozenset({gone}),
        )

    hass.config.language = "de"
    coord = _coordinator(hass, _without(DAY))
    (call,) = await _fetch(coord)
    # The other register is there, so the text must not claim that nothing was
    # recorded.
    assert (
        f"hat den ganzen Tag keine Zählerstände für {name} aufgezeichnet"
        in call.args[1]
    )
    following = DAY + timedelta(days=1)
    coord._client.result = _without(following)
    assert await _fetch(coord, following) == []
    assert coord.data[SENSOR_DATE] == following.isoformat()


async def test_a_day_without_import_publishes_the_feedin(hass: HomeAssistant):
    coord = _coordinator(
        hass,
        _process(
            _readings(MIDNIGHT, CLOSING, obis=(OBIS_EXPORT,)),
            known_registers=frozenset({OBIS_IMPORT, OBIS_EXPORT}),
        ),
    )
    await _fetch(coord)
    assert coord.data[SENSOR_DAILY_FEEDIN_TOTAL] == pytest.approx(1.92)
    assert coord.data[SENSOR_METER_FEEDIN_PREV_DAY_CLOSE] == pytest.approx(501.92)
    # Never 0, which Home Assistant would read as a meter reset.
    assert {
        key for key, value in coord.data.items() if value is None
    } == {
        SENSOR_DAILY_CONSUMPTION_TOTAL,
        SENSOR_METER_CONSUMPTION_PREV_DAY_CLOSE,
        *(f"daily_consumption_slot_{n}" for n in (1, 2, 3)),
        *(f"meter_consumption_switch_{n}" for n in (1, 2, 3, 4)),
    }


async def test_placeholders_do_not_count_as_the_other_registers_readings(
    hass: HomeAssistant,
):
    # The feed-in needs no reading at 17:00, but it has none there either.
    _title, message = await _german_notice(
        hass,
        _process(
            _with_placeholders(
                _readings(MIDNIGHT, CLOSING), _gap(AT_17 - 4 * STEP, 8)
            )
        ),
    )
    assert "hat von 16:00 bis 17:45 Uhr keine Zählerstände aufgezeichnet" in message


async def test_waiting_for_the_closing_reading_is_no_failure(hass: HomeAssistant):
    coord = _coordinator(hass, SmgwDayNotClosedError("closing missing"))
    delays = []

    def _later(_hass, delay, _action):
        delays.append(delay)
        return lambda: None

    with patch.object(coordinator, "async_call_later", _later):
        await coord._run_fetch_with_retry(DAY)
    assert delays == [15 * 60]
    assert coord._unsub_retry is not None
    assert coord._retry_attempt == 0
    assert not [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
    await coord.async_unload()


async def test_removing_the_entry_takes_its_notices_down(hass: HomeAssistant):
    coord = _coordinator(hass, None)
    entry = coord.config_entry
    with (
        freeze_time("2026-12-27 12:00:00+00:00"),
        patch("custom_components.smgw_han.persistent_notification") as pn,
    ):
        await async_remove_entry(hass, entry)
    dismissed = {call.args[1] for call in pn.async_dismiss.call_args_list}
    assert reading_gap_notification_id(entry.entry_id, DAY) in dismissed


# --- export ------------------------------------------------------------------

META = {
    "meter_id": "METER",
    "from": "2026-12-26",
    "to": "2026-12-27",
    "zones": [(f"{t:%H:%M}", name) for t, name in ZONES],
}
INTERPOLATED, DERIVED, UNKNOWN = "00F8CBAD", "00FFF2CC", "00FFC7CE"


def _marks(sheet, day: date) -> dict[str, str]:
    """Header -> fill colour of the marked cells in this day's row."""
    header = [cell.value for cell in sheet[1]]
    row = next(r for r in sheet.iter_rows(min_row=2) if r[0].value == str(day))
    return {
        name: cell.fill.start_color.rgb
        for name, cell in zip(header, row)
        if cell.fill.fill_type == "solid"
    }


def _workbook(tmp_path, readings, start=MIDNIGHT, end=None, known=frozenset()):
    """The workbook of an export from ``start`` to ``end`` (default: all)."""
    path = tmp_path / "out.xlsx"
    summary = build_daily_summary(readings, lambda _day: ZONES)
    gaps = incomplete_days(
        readings, lambda _day: ZONES, start,
        end or max(r.timestamp for r in readings), known,
    )
    write_xlsx(path, readings, summary, {**META, "incomplete_days": gaps})
    return load_workbook(path), summary


def _status(wb) -> list[str]:
    """The lines of the section "Datenstand"."""
    lines = [cell.value for cell in wb["Definition"]["A"]]
    start = lines.index("Datenstand") + 1
    return lines[start:lines.index(None, start)]


def test_the_export_matches_the_nightly_values():
    readings = _readings(MIDNIGHT, CLOSING + STEP, without=[AT_17, CLOSING])
    daily = _process(readings)
    summary = build_daily_summary(readings, lambda _day: ZONES)[0]
    assert summary.zone_consumptions == daily.zone_totals
    assert summary.consumption_total == daily.daily_import_total
    assert summary.import_end == daily.import_boundaries[-1]
    assert summary.export_end == daily.export_next_midnight
    assert summary.interpolated == daily.interpolated
    assert summary.interpolated_zones == set(daily.interpolated_zones)
    assert summary.to_dict()["interpolated"][0] == {
        "timestamp": "2026-12-26T17:00:01",
        "obis_code": OBIS_IMPORT,
        "value": 1006.9,
        "max_deviation": 0.2,
    }


def test_a_placeholder_is_marked_but_stays_in_the_raw_data(tmp_path):
    readings = _with_placeholders(_readings(MIDNIGHT, CLOSING), [AT_17])
    wb, (summary,) = _workbook(tmp_path, readings)
    assert summary.zone_consumptions == _process(readings).zone_totals
    assert _marks(wb["Tarifzonen"], DAY)["Bezug 17:00 (kWh)"] == INTERPOLATED
    assert _status(wb)[0].startswith("Dem SMGW fehlt 1 benötigter Zählerstand.")
    raw = [[cell.value for cell in row] for row in wb["Rohdaten"].iter_rows()]
    assert len(raw) == len(readings) + 1
    assert [row[5] for row in raw if row[0] == "2026-12-26 17:00:00"] == [
        "not_present", "not_present",
    ]


def test_the_export_shows_a_day_without_closing_like_the_nightly_fetch():
    # Nothing recorded from 21:00 to 03:00.
    outage = _gap(datetime(2026, 12, 26, 21, 0, 1), 24)
    readings = _readings(MIDNIGHT, CLOSING + timedelta(days=1), without=outage)
    today, tomorrow = build_daily_summary(readings, lambda _day: ZONES)
    for summary in (today, tomorrow):
        nightly = _process(readings, day=summary.day)
        assert summary.zone_consumptions == nightly.zone_totals
        assert summary.import_end == nightly.import_boundaries[-1]
        assert summary.consumption_total is nightly.daily_import_total is None
    assert today.zone_consumptions["HT"] is not None
    assert tomorrow.zone_consumptions["ST"] is not None


def test_the_workbook_colours_a_missing_switch_reading(tmp_path):
    wb, _summary = _workbook(
        tmp_path, _readings(MIDNIGHT, CLOSING + STEP, without=[AT_17])
    )
    assert _marks(wb["Tarifzonen"], DAY) == {
        "Bezug 17:00 (kWh)": INTERPOLATED,
        "Verbrauch ST (kWh)": DERIVED,
        "Verbrauch HT (kWh)": DERIVED,
    }
    assert _marks(wb["Tagesendwerte"], DAY) == {}

    assert _status(wb) == [
        "Dem SMGW fehlt 1 benötigter Zählerstand. Tagesendwerte und Tarifzonen "
        "sind trotzdem vollständig, weil er interpoliert wurde (farbig markiert).",
        "Das ist fachlich zulässig: Das VDE-FNN-Regelwerk zur Ersatzwertbildung "
        "(Ergänzung zur VDE-AR-N 4400, Dezember 2026, MVE024) erlaubt die "
        "Interpolation bei bis zu 7 fehlenden Zählerständen in Folge.",
        "Das Blatt „Rohdaten“ sowie die CSV- und die CMS-Datei enthalten nur, "
        "was das SMGW aufgezeichnet hat.",
        "Zelle in dieser Farbe: interpolierter Zählerstand",
        "Zelle in dieser Farbe: Verbrauch oder Einspeisung, mit einem "
        "interpolierten Zählerstand berechnet",
        "Interpoliert: 2026-12-26 17:00:01, 1.8.0 Bezug: 1006,9000 kWh, "
        "berechnet aus 1006,7000 kWh (2026-12-26 16:45:01) und 1007,1000 kWh "
        "(2026-12-26 17:15:01), höchstens 0,2000 kWh Abweichung",
    ]


def test_the_workbook_colours_a_missing_midnight_on_both_days(tmp_path):
    wb, _summary = _workbook(
        tmp_path,
        _readings(MIDNIGHT, CLOSING + timedelta(days=1), without=[CLOSING]),
    )
    total = {
        "Verbrauch NT (kWh)": DERIVED,
        "Gesamtverbrauch 00:00-24:00 (kWh)": DERIVED,
        "Einspeisung gesamt (kWh)": DERIVED,
    }
    assert _marks(wb["Tarifzonen"], DAY) == {
        "Bezug Folgetag 00:00 (kWh)": INTERPOLATED, **total,
    }
    assert _marks(wb["Tarifzonen"], DAY + timedelta(days=1)) == {
        "Bezug 00:00 (kWh)": INTERPOLATED, **total,
    }
    assert _marks(wb["Tagesendwerte"], DAY) == {
        "1.8.0 Bezug (kWh)": INTERPOLATED,
        "2.8.0 Einspeisung (kWh)": INTERPOLATED,
    }
    # One reading per register, although it belongs to two days.
    lines = _status(wb)
    assert lines[0].startswith("Dem SMGW fehlen 2 benötigte Zählerstände.")
    assert len(
        [t for t in lines if t.startswith("Interpoliert: 2026-12-27 00:00:01")]
    ) == 2


def test_raw_data_holds_measured_readings_only(tmp_path):
    readings = _readings(MIDNIGHT, CLOSING + STEP, without=[AT_17])
    wb, _summary = _workbook(tmp_path, readings)
    assert wb["Rohdaten"].max_row == len(readings) + 1
    stamps = {row[0].value for row in wb["Rohdaten"].iter_rows(min_row=2)}
    assert "2026-12-26 17:00:01" not in stamps
    write_readings_csv(tmp_path / "out.csv", readings)
    # Local time is the first column; 17:00 UTC (18:00 local) is there.
    lines = (tmp_path / "out.csv").read_text(encoding="utf-8-sig").splitlines()
    assert not [line for line in lines if line.startswith("2026-12-26 17:00:01")]


def test_a_complete_export_says_so(tmp_path):
    wb, _summary = _workbook(tmp_path, _readings(MIDNIGHT, CLOSING))
    assert _status(wb) == [
        "Das SMGW hat alle im Zeitraum benötigten Zählerstände geliefert. "
        "Tagesendwerte und Tarifzonen sind vollständig."
    ]


def test_a_gap_that_no_daily_value_needs_does_not_matter(tmp_path):
    # Ten missing readings between two tariff switches.
    gap = _gap(datetime(2026, 12, 26, 8, 0, 1), 10)
    readings = _readings(MIDNIGHT, CLOSING, without=gap)
    wb, _summary = _workbook(tmp_path, readings)
    assert _status(wb)[0].startswith("Das SMGW hat alle im Zeitraum benötigten")
    assert _process(readings).missing == []


def test_the_workbook_marks_what_a_long_gap_leaves_unknown(tmp_path):
    gap = _gap(AT_17 - 4 * STEP, 8)
    wb, _summary = _workbook(tmp_path, _readings(MIDNIGHT, CLOSING, without=gap))
    assert _marks(wb["Tarifzonen"], DAY) == {
        "Bezug 17:00 (kWh)": UNKNOWN,
        "Verbrauch ST (kWh)": UNKNOWN,
        "Verbrauch HT (kWh)": UNKNOWN,
    }
    assert _marks(wb["Tagesendwerte"], DAY) == {}
    lines = _status(wb)
    assert lines[0] == (
        "Dem SMGW fehlen Zählerstände. Tagesendwerte und Tarifzonen sind "
        "deshalb unvollständig (hellrot markiert). Betroffene Tage: 2026-12-26."
    )
    assert "nur bei höchstens 7 fehlenden Zählerständen in Folge" in lines[1]
    assert lines[-1] == (
        "Zelle in dieser Farbe: unbekannt, weil ein Zählerstand fehlt"
    )


def test_days_without_a_row_are_named_too(tmp_path):
    # Nothing recorded from the 27th 10:00 to the 30th 10:00.
    last = MIDNIGHT + timedelta(days=5)
    outage = _gap(datetime(2026, 12, 27, 10, 0, 1), 3 * 96)
    wb, summary = _workbook(tmp_path, _readings(MIDNIGHT, last, without=outage))
    # The 27th still has its first window, the two days after it have nothing.
    assert [s.day.day for s in summary] == [26, 27, 30]
    assert "Betroffene Tage: 2026-12-27 bis 2026-12-30." in _status(wb)[0]


def test_the_chosen_range_is_not_a_gap(tmp_path):
    start, end = datetime(2026, 12, 26, 10, 0), datetime(2026, 12, 28, 9, 0)
    readings = _readings(datetime(2026, 12, 26, 10, 0, 1), end)
    wb, _summary = _workbook(tmp_path, readings, start, end)
    assert _status(wb) == [
        "Das SMGW hat alle im Zeitraum benötigten Zählerstände geliefert. "
        "Tagesendwerte und Tarifzonen sind vollständig.",
        "Ein Tag, den der Zeitraum nur teilweise umfasst, hat leere Zellen.",
    ]
    assert _marks(wb["Tarifzonen"], DAY) == {}


def test_a_meter_without_feedin_lacks_nothing(tmp_path):
    readings = _readings(MIDNIGHT, CLOSING, obis=(OBIS_IMPORT,))
    wb, _summary = _workbook(tmp_path, readings, known=frozenset({OBIS_IMPORT}))
    assert len(_status(wb)) == 1
    assert _marks(wb["Tarifzonen"], DAY) == {}


@pytest.mark.parametrize(
    ("left", "tariff", "closing"),
    [
        (OBIS_IMPORT, {"Einspeisung gesamt (kWh)"}, "2.8.0 Einspeisung (kWh)"),
        (
            OBIS_EXPORT,
            {
                *(f"Bezug {t:%H:%M} (kWh)" for t, _name in ZONES),
                "Bezug Folgetag 00:00 (kWh)",
                *(f"Verbrauch {name} (kWh)" for name in ("NT", "ST", "HT")),
                "Gesamtverbrauch 00:00-24:00 (kWh)",
            },
            "1.8.0 Bezug (kWh)",
        ),
    ],
)
def test_a_known_register_missing_in_the_whole_export_is_a_gap(
    tmp_path, left, tariff, closing
):
    # The export itself does not show that the meter has the other register.
    readings = _readings(MIDNIGHT, CLOSING, obis=(left,))
    wb, _summary = _workbook(
        tmp_path, readings, known=frozenset({OBIS_IMPORT, OBIS_EXPORT})
    )
    assert "unvollständig" in _status(wb)[0]
    assert "Betroffene Tage: 2026-12-26." in _status(wb)[0]
    assert _marks(wb["Tarifzonen"], DAY) == dict.fromkeys(tariff, UNKNOWN)
    assert _marks(wb["Tagesendwerte"], DAY) == {closing: UNKNOWN}


# --- texts -------------------------------------------------------------------


def _texts(language: str) -> dict[str, str]:
    data = json.loads(
        (PACKAGE / "translations" / f"{language}.json").read_text(encoding="utf-8")
    )
    return {
        **{
            f"{key}.{part}": text
            for key, notice in data["issues"].items()
            if key.startswith("reading_gap_")
            for part, text in notice.items()
        },
        **{
            key: value["message"]
            for key, value in data["exceptions"].items()
            if key.startswith("gap_")
        },
    }


def test_the_notice_texts_fit_together():
    english, german = _texts("en"), _texts("de")
    assert coordinator._READING_GAP_FALLBACK == english
    assert german.keys() == english.keys()
    for key, text in english.items():
        fields = set(re.findall(r"{(\w+)}", text))
        assert set(re.findall(r"{(\w+)}", german[key])) == fields, key
