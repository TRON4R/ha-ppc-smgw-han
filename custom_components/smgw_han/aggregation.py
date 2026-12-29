"""Tolerant per-day aggregation of raw SMGW readings for the export service.

Unlike :func:`smgw_client.SmgwClient._process_readings` (which rejects a target
day without any usable value or with contradicting readings), this module
aggregates an arbitrary multi-day range and leaves missing values as ``None``
so a single incomplete day never aborts the whole export. A short gap is
interpolated exactly like in the nightly fetch, and a day without a closing
reading still shows the values that do not need it. The daily-end-value
and tariff-zone layout mirrors the standalone ``smgw_tagesendwerte_to_excel``
script the owner already uses.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from .const import OBIS_EXPORT, OBIS_IMPORT
from .smgw_client import (
    READING_GRID,
    InterpolatedReading,
    MeterReading,
    MissingReading,
    TariffZones,
    missing_reading,
    resolve_boundary,
)


@dataclass
class DailySummary:
    """Aggregated values for a single calendar day.

    The "end value" of day D is the first cumulative reading at 00:00 of the
    following day (D+1), which is the cleanest closing value for a cumulative
    register. Consumption splits follow the configured tariff zones: segments
    sharing a zone name are summed into one value; a zone with any missing
    boundary reading is ``None``.

    ``interpolated_import`` and ``interpolated_export`` hold the boundary
    readings that were interpolated, keyed "start", "HH:MM" (tariff switch) or
    "end"; ``interpolated_zones`` names the zones calculated from one.
    """

    day: date
    start_timestamp: datetime | None  # actual time of the D 00:00 reading
    end_timestamp: datetime | None  # actual time of the D+1 00:00 reading
    import_end: float | None  # 1.8.0 cumulative reading at D+1 00:00
    export_end: float | None  # 2.8.0 cumulative reading at D+1 00:00
    import_start: float | None  # 1.8.0 at D 00:00
    import_switches: dict[str, float | None]  # 1.8.0 at each inner boundary ("HH:MM")
    zone_consumptions: dict[str, float | None]  # zone name -> kWh (or None)
    consumption_total: float | None
    feedin_total: float | None
    interpolated_import: dict[str, InterpolatedReading] = field(
        default_factory=dict
    )
    interpolated_export: dict[str, InterpolatedReading] = field(
        default_factory=dict
    )
    interpolated_zones: frozenset[str] = frozenset()

    @property
    def interpolated(self) -> list[InterpolatedReading]:
        """Every interpolated reading of the day, import first."""
        return [
            *self.interpolated_import.values(),
            *self.interpolated_export.values(),
        ]

    def to_dict(self) -> dict:
        """Serializable representation for the service response variable."""
        return {
            "day_of_summary": self.day.isoformat(),
            "start_timestamp": (
                self.start_timestamp.isoformat()
                if self.start_timestamp
                else None
            ),
            "end_timestamp": (
                self.end_timestamp.isoformat() if self.end_timestamp else None
            ),
            "import_end": self.import_end,
            "export_end": self.export_end,
            "import_start": self.import_start,
            "import_switches": dict(self.import_switches),
            "zones": dict(self.zone_consumptions),
            "consumption_total": self.consumption_total,
            "feedin_total": self.feedin_total,
            "interpolated": [
                {
                    "timestamp": reading.timestamp.isoformat(),
                    "obis_code": reading.obis_code,
                    "value": reading.value,
                    "max_deviation": reading.max_deviation,
                }
                for reading in self.interpolated
            ],
        }


def _diff(a: float | None, b: float | None) -> float | None:
    """Return ``b - a`` rounded to 4 decimals, or ``None`` if either is missing."""
    if a is None or b is None:
        return None
    return round(b - a, 4)


def _by_day(
    readings: list[MeterReading],
) -> dict[date, list[tuple[int, MeterReading]]]:
    """Readings grouped by calendar day, each tagged with its list position."""
    days: dict[date, list[tuple[int, MeterReading]]] = {}
    for position, reading in enumerate(readings):
        days.setdefault(reading.timestamp.date(), []).append((position, reading))
    return days


def _near(
    days: dict[date, list[tuple[int, MeterReading]]], day: date
) -> list[MeterReading]:
    """All readings of ``day`` and its two neighbours, in original list order.

    Every boundary of a day lies between its 00:00 and the next day's 00:00,
    and the lookups accept readings at most minutes away (or, on the spring
    DST day, an hour later), so no candidate can lie outside these three
    days. Scanning only them instead of the whole range turns the summary
    from quadratic into linear: a quarter took 9.5 s, nine months 63 s on a
    desktop PC before (2026-10-03), well under a second afterwards. Keeping
    the original order keeps every tie-break of the lookups unchanged, so
    the result is identical to scanning everything.
    """
    tagged = [
        item
        for neighbour in (day - timedelta(days=1), day, day + timedelta(days=1))
        for item in days.get(neighbour, ())
    ]
    tagged.sort(key=lambda item: item[0])
    return [reading for _position, reading in tagged]


def build_daily_summary(
    readings: list[MeterReading],
    zones_for: Callable[[date], TariffZones],
    start: datetime | None = None,
    end: datetime | None = None,
) -> list[DailySummary]:
    """Aggregate raw readings into one :class:`DailySummary` per calendar day.

    ``zones_for`` answers, for one calendar day, which parsed tariff-zone
    definition applies to it (ordered ``(time, name)`` pairs, the first at
    00:00). It is a function rather than a fixed list because an export may
    span a scheduled zone change: a range crossing New Year has to split
    December by last year's windows and January by this year's, which is the
    whole point of scheduling one (see zone_schedule.py). For a range without
    a change it simply returns the same list for every day.

    ``start`` and ``end`` are the requested range; ``readings`` may reach
    beyond it (the neighbours of a missing midnight), but only days inside it
    get a row. Without them the span of ``readings`` counts. A day is included
    if it has a closing value, or if that one is missing in the gateway's data
    and at least one tariff window is complete (the rule of the nightly fetch).
    """
    if not readings:
        return []

    import_by_day = _by_day([r for r in readings if r.obis_code == OBIS_IMPORT])
    export_by_day = _by_day([r for r in readings if r.obis_code == OBIS_EXPORT])

    first = min(r.timestamp for r in readings)
    last = max(r.timestamp for r in readings)
    start, end = start or first, end or last
    first_day = max(first, start).date()
    last_day = min(last, end).date()

    summaries: list[DailySummary] = []
    day = first_day
    while day <= last_day:
        zones = zones_for(day)
        next_day = day + timedelta(days=1)
        import_readings = _near(import_by_day, day)
        export_readings = _near(export_by_day, day)
        # Segment boundaries: each configured segment start (second :01, like
        # the strict daily processing) plus next-day midnight as the closer.
        boundary_times = [
            datetime(day.year, day.month, day.day, t.hour, t.minute, 1)
            for t, _name in zones
        ]
        boundary_times.append(
            datetime(next_day.year, next_day.month, next_day.day, 0, 0, 1)
        )

        boundary_rs = [
            resolve_boundary(import_readings, bt) for bt in boundary_times
        ]
        boundary_vals = [r.value if r else None for r in boundary_rs]
        export_start = resolve_boundary(export_readings, boundary_times[0])
        export_end = resolve_boundary(export_readings, boundary_times[-1])

        # Sum segment diffs per zone name; any missing boundary makes the
        # affected zone(s) None while the other zones stay computable.
        zone_consumptions: dict[str, float | None] = {}
        for i, (_t, name) in enumerate(zones):
            seg = _diff(boundary_vals[i], boundary_vals[i + 1])
            if name in zone_consumptions:
                prev = zone_consumptions[name]
                zone_consumptions[name] = (
                    None
                    if prev is None or seg is None
                    else round(prev + seg, 4)
                )
            else:
                zone_consumptions[name] = seg

        import_switches = {
            t.strftime("%H:%M"): boundary_vals[i]
            for i, (t, _name) in enumerate(zones)
            if i > 0
        }

        # Representative timestamps of the day's boundary readings.
        start_reading = boundary_rs[0] or export_start
        end_reading = boundary_rs[-1] or export_end

        labels = ["start", *(t.strftime("%H:%M") for t, _n in zones[1:]), "end"]
        interpolated_import = {
            label: r
            for label, r in zip(labels, boundary_rs)
            if isinstance(r, InterpolatedReading)
        }
        interpolated_export = {
            label: r
            for label, r in (("start", export_start), ("end", export_end))
            if isinstance(r, InterpolatedReading)
        }
        interpolated_zones = frozenset(
            name
            for i, (_t, name) in enumerate(zones)
            if labels[i] in interpolated_import
            or labels[i + 1] in interpolated_import
        )

        export_start_val = export_start.value if export_start else None
        export_end_val = export_end.value if export_end else None

        summary = DailySummary(
            day=day,
            start_timestamp=start_reading.timestamp if start_reading else None,
            end_timestamp=end_reading.timestamp if end_reading else None,
            import_end=boundary_vals[-1],
            export_end=export_end_val,
            import_start=boundary_vals[0],
            import_switches=import_switches,
            zone_consumptions=zone_consumptions,
            consumption_total=_diff(boundary_vals[0], boundary_vals[-1]),
            feedin_total=_diff(export_start_val, export_end_val),
            interpolated_import=interpolated_import,
            interpolated_export=interpolated_export,
            interpolated_zones=interpolated_zones,
        )

        # The last day of a range typically has just a start reading, because
        # the range ends before its closing one. Such an incomplete boundary
        # day would show up as a confusing date-only row. A day whose closing
        # reading lies inside the range but is missing keeps what is left of
        # it, like in the nightly fetch.
        if (
            summary.import_end is not None
            or summary.export_end is not None
            or (
                boundary_times[-1] <= end
                and any(
                    a is not None and b is not None
                    for a, b in zip(boundary_vals, boundary_vals[1:])
                )
            )
        ):
            summaries.append(summary)

        day = next_day

    return summaries


def incomplete_days(
    readings: list[MeterReading],
    zones_for: Callable[[date], TariffZones],
    start: datetime,
    end: datetime,
    known_registers: frozenset[str] = frozenset(),
) -> dict[date, dict[str, MissingReading]]:
    """The days of an export that lack a reading the gateway should have.

    Only boundaries inside the requested range count: a range starting at
    10:00 has no 00:00 reading for its first day, and nothing is missing. A
    range ending at 00:15 closes the day before and does not touch the next.
    Only registers the meter has are looked at: those that occur in the export
    and ``known_registers``, the ones it has delivered before. Without the
    latter, a register missing in the whole range would pass for one the meter
    lacks, and the export would call itself complete. The readings of a day are
    keyed like :attr:`DailySummary.interpolated_import`, those of the feed-in
    register with an "export " in front.
    """
    registers = {
        obis: _by_day([r for r in readings if r.obis_code == obis])
        for obis in (OBIS_IMPORT, OBIS_EXPORT)
    }
    result: dict[date, dict[str, MissingReading]] = {}
    day = start.date()
    while (
        opening := datetime(day.year, day.month, day.day, 0, 0, 1)
    ) + READING_GRID <= end:
        edges = {"start": opening, "end": opening + timedelta(days=1)}
        switches = {
            t.strftime("%H:%M"): opening.replace(hour=t.hour, minute=t.minute)
            for t, _name in zones_for(day)[1:]
        }
        for obis, prefix, boundaries in (
            (OBIS_IMPORT, "", {**edges, **switches}),
            (OBIS_EXPORT, "export ", edges),
        ):
            if not registers[obis] and obis not in known_registers:
                continue
            near = _near(registers[obis], day)
            for label, moment in boundaries.items():
                if start <= moment <= end and resolve_boundary(near, moment) is None:
                    result.setdefault(day, {})[prefix + label] = missing_reading(
                        near, obis, moment
                    )
        day += timedelta(days=1)
    return result
