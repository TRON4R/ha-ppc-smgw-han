"""Tests for aggregation.build_daily_summary (tolerant range aggregation)."""

from __future__ import annotations

from datetime import date, datetime, time
from pathlib import Path

import pytest

from custom_components.smgw_han import aggregation
from custom_components.smgw_han.aggregation import _diff, build_daily_summary
from custom_components.smgw_han.cms_parser import parse_cms_readings
from custom_components.smgw_han.const import OBIS_EXPORT, OBIS_IMPORT
from custom_components.smgw_han.smgw_client import MeterReading

FIXTURES = Path(__file__).parent / "fixtures"


def _fixed(zones):
    """Zone resolver for a range without a scheduled change.

    ``build_daily_summary`` resolves the layout per day so an export crossing
    a scheduled zone change splits each side by its own windows; these tests
    use one layout for the whole range.
    """
    return lambda _day: zones

GO_ZONES = [(time(0, 0), "Go"), (time(5, 0), "Standard")]

HEAT_ZONES = [
    (time(0, 0), "Standard"),
    (time(2, 0), "Niedrig"),
    (time(6, 0), "Standard"),
    (time(12, 0), "Niedrig"),
    (time(16, 0), "Standard"),
    (time(18, 0), "Hoch"),
    (time(21, 0), "Standard"),
]


def _imp(ts: datetime, value: float) -> MeterReading:
    return MeterReading(ts, OBIS_IMPORT, value, "kWh", "valid")


def _exp(ts: datetime, value: float) -> MeterReading:
    return MeterReading(ts, OBIS_EXPORT, value, "kWh", "valid")


def test_empty_returns_empty():
    assert build_daily_summary([], _fixed(GO_ZONES)) == []


def test_single_zone_has_no_switch_values():
    readings = [
        _imp(datetime(2026, 5, 15, 0, 0, 1), 1000.0),
        _imp(datetime(2026, 5, 16, 0, 0, 1), 1010.0),
    ]
    s = build_daily_summary(readings, _fixed([(time(0, 0), "Standard")]))[0]
    assert s.zone_consumptions == {"Standard": 10.0}
    assert s.consumption_total == 10.0
    assert s.import_switches == {}


def test_diff_none_propagation():
    assert _diff(None, 5.0) is None
    assert _diff(5.0, None) is None
    assert _diff(1.0, 3.5) == 2.5


def test_single_complete_day_is_summarized():
    readings = [
        _imp(datetime(2026, 5, 15, 0, 0, 1), 1000.0),
        _imp(datetime(2026, 5, 15, 5, 0, 1), 1002.5),
        _imp(datetime(2026, 5, 16, 0, 0, 1), 1010.0),
        _exp(datetime(2026, 5, 15, 0, 0, 1), 500.0),
        _exp(datetime(2026, 5, 16, 0, 0, 1), 503.0),
    ]
    out = build_daily_summary(readings, _fixed(GO_ZONES))
    # Day 15 has a closing value (the 16th 00:00 reading); day 16 has only a
    # start reading and no end value, so it must be dropped.
    assert [s.day for s in out] == [date(2026, 5, 15)]
    s = out[0]
    assert s.zone_consumptions == {"Go": 2.5, "Standard": 7.5}
    assert s.import_switches == {"05:00": 1002.5}
    assert s.consumption_total == 10.0
    assert s.feedin_total == 3.0
    assert s.import_end == 1010.0


def test_heat_zones_summed_per_name():
    boundary_values = [
        (time(0, 0), 1000.0),
        (time(2, 0), 1001.0),
        (time(6, 0), 1003.0),
        (time(12, 0), 1006.0),
        (time(16, 0), 1010.0),
        (time(18, 0), 1015.0),
        (time(21, 0), 1021.0),
    ]
    readings = [
        _imp(datetime(2026, 5, 15, t.hour, t.minute, 1), v)
        for t, v in boundary_values
    ]
    readings.append(_imp(datetime(2026, 5, 16, 0, 0, 1), 1028.0))

    out = build_daily_summary(readings, _fixed(HEAT_ZONES))
    assert len(out) == 1
    s = out[0]
    assert s.zone_consumptions == {
        "Standard": 16.0,
        "Niedrig": 6.0,
        "Hoch": 6.0,
    }
    assert s.consumption_total == 28.0
    assert s.import_switches == {
        "02:00": 1001.0,
        "06:00": 1003.0,
        "12:00": 1006.0,
        "16:00": 1010.0,
        "18:00": 1015.0,
        "21:00": 1021.0,
    }


def test_to_dict_keys_and_boundary_timestamps():
    readings = [
        _imp(datetime(2026, 5, 15, 0, 0, 1), 1000.0),
        _imp(datetime(2026, 5, 15, 5, 0, 1), 1002.5),
        _imp(datetime(2026, 5, 16, 0, 0, 1), 1010.0),
    ]
    d = build_daily_summary(readings, _fixed(GO_ZONES))[0].to_dict()
    assert d["day_of_summary"] == "2026-05-15"  # renamed from "date"
    assert "date" not in d
    assert d["start_timestamp"] == "2026-05-15T00:00:01"  # D 00:00 reading
    assert d["end_timestamp"] == "2026-05-16T00:00:01"  # D+1 00:00 reading
    assert d["zones"] == {"Go": 2.5, "Standard": 7.5}
    assert d["import_switches"] == {"05:00": 1002.5}


def test_day_without_end_value_is_excluded():
    # Only a start reading -> no closing value -> no date-only row emitted.
    readings = [_imp(datetime(2026, 5, 15, 0, 0, 1), 1000.0)]
    assert build_daily_summary(readings, _fixed(GO_ZONES)) == []


def test_a_missing_closing_reading_keeps_the_zones_before_it():
    # The day's end lies inside the export, only its reading is missing: the
    # zones that do not need it stay, like in the nightly fetch.
    readings = [
        _imp(datetime(2026, 5, 15, 0, 0, 1), 1000.0),
        _imp(datetime(2026, 5, 15, 5, 0, 1), 1002.5),
        _imp(datetime(2026, 5, 16, 5, 0, 1), 1012.0),
        _imp(datetime(2026, 5, 17, 0, 0, 1), 1020.0),
    ]
    first, second = build_daily_summary(readings, _fixed(GO_ZONES))
    assert first.zone_consumptions == {"Go": 2.5, "Standard": None}
    assert first.consumption_total is None
    assert first.import_end is None
    assert second.zone_consumptions == {"Go": None, "Standard": 8.0}


def test_only_days_of_the_requested_range_get_a_row():
    readings = [
        _imp(datetime(2026, 5, 14, 5, 0, 1), 990.0),
        _imp(datetime(2026, 5, 15, 0, 0, 1), 1000.0),
        _imp(datetime(2026, 5, 15, 5, 0, 1), 1002.5),
        _imp(datetime(2026, 5, 16, 0, 15, 1), 1010.0),
    ]
    start, end = datetime(2026, 5, 15), datetime(2026, 5, 16, 0, 15)
    out = build_daily_summary(readings, _fixed(GO_ZONES), start, end)
    assert [s.day for s in out] == [start.date()]
    # The same day cut off in the evening has no closing reading to miss.
    assert build_daily_summary(
        readings[:-1], _fixed(GO_ZONES), start, datetime(2026, 5, 15, 20, 0)
    ) == []


def test_missing_tariff_switch_leaves_partial_values_none():
    # Start + end present but no reading near the tariff switch time.
    readings = [
        _imp(datetime(2026, 5, 15, 0, 0, 1), 1000.0),
        _imp(datetime(2026, 5, 16, 0, 0, 1), 1010.0),
    ]
    out = build_daily_summary(readings, _fixed(GO_ZONES))
    assert len(out) == 1
    s = out[0]
    assert s.consumption_total == 10.0  # start..end still computable
    assert s.zone_consumptions == {"Go": None, "Standard": None}


def test_missing_inner_boundary_affects_only_adjacent_zones():
    # Heat config with the 12:00 reading missing: only the zones touching
    # that boundary (Niedrig 12-16 and Standard 06-12) become None; "Hoch"
    # and the total stay computable.
    boundary_values = [
        (time(0, 0), 1000.0),
        (time(2, 0), 1001.0),
        (time(6, 0), 1003.0),
        # 12:00 missing
        (time(16, 0), 1010.0),
        (time(18, 0), 1015.0),
        (time(21, 0), 1021.0),
    ]
    readings = [
        _imp(datetime(2026, 5, 15, t.hour, t.minute, 1), v)
        for t, v in boundary_values
    ]
    readings.append(_imp(datetime(2026, 5, 16, 0, 0, 1), 1028.0))

    s = build_daily_summary(readings, _fixed(HEAT_ZONES))[0]
    assert s.zone_consumptions["Hoch"] == 6.0
    assert s.zone_consumptions["Standard"] is None  # 06-12 segment broken
    assert s.zone_consumptions["Niedrig"] is None  # 12-16 segment broken
    assert s.consumption_total == 28.0
    assert s.import_switches["12:00"] is None


# ----------------------------------------------------------------------
# Per-day candidate lists (3.9.0): same result as scanning everything
# ----------------------------------------------------------------------


def _full_scan(days, _day):
    """The old lookup: every reading of the range, in original order."""
    return [
        reading
        for _position, reading in sorted(
            (item for items in days.values() for item in items),
            key=lambda item: item[0],
        )
    ]


@pytest.mark.parametrize(
    "fixture",
    [
        "cms_sample.xml.cms",
        "cms_dst_spring_2026-03-29.xml.cms",
        "cms_dst_autumn_2025-10-26.xml.cms",
    ],
)
@pytest.mark.parametrize("zones", [GO_ZONES, HEAT_ZONES])
def test_per_day_lookup_matches_the_full_scan(monkeypatch, fixture, zones):
    """Each boundary only looks at its own day and the two neighbours.

    That made the summary linear instead of quadratic; on real exports,
    including both DST days and a boundary inside the change hour (Heat at
    02:00), it must give exactly what the full scan gave.
    """
    readings = parse_cms_readings((FIXTURES / fixture).read_bytes())
    fast = build_daily_summary(readings, _fixed(zones))
    monkeypatch.setattr(aggregation, "_near", _full_scan)
    slow = build_daily_summary(readings, _fixed(zones))
    assert [s.to_dict() for s in fast] == [s.to_dict() for s in slow]
    assert fast
