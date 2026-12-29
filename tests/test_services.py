"""Tests for services._resolve_coordinator and the run_export core."""

from __future__ import annotations

import os
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from openpyxl import load_workbook
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from ha_testing import MockConfigEntry
from yarl import URL

from custom_components.smgw_han.const import DOMAIN, OBIS_IMPORT
from custom_components.smgw_han.services import (
    DEVICE_NAME_MAX_CHARS,
    _cms_name_with_device,
    _device_suffix,
    _resolve_coordinator,
    _sanitize,
    async_setup_services,
    build_links_markdown,
    run_export,
)

NOTIFY = "custom_components.smgw_han.services.persistent_notification.async_create"

FIXTURE = Path(__file__).parent / "fixtures" / "cms_sample.xml.cms"
# A real export of the owner's old gateway, signature included.
SIGNED = Path(__file__).parent / "fixtures" / "cms_dst_spring_2026-03-29.xml.cms"
AUTUMN = Path(__file__).parent / "fixtures" / "cms_dst_autumn_2025-10-26.xml.cms"


@pytest.fixture(autouse=True)
def _enable(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
async def _http(hass: HomeAssistant):
    """Set up http, as the manifest dependency does in production.

    Signing the download links needs the auth setup http brings along.
    """
    assert await async_setup_component(hass, "http", {})


class FakeCoordinator:
    """Stand-in for the coordinator: serves the signed CMS bytes for the range.

    run_export now sources its data from a single CMS download, so the export
    fixture (3 import + 2 export readings, one summarized day) drives the
    assertions below.
    """

    target_meter_id = "1lgz0072999211"
    device_name = None  # unnamed: filenames stay as they were pre-3.5.2
    firmware_version = None
    known_registers = frozenset()
    tariff_zones = [(time(0, 0), "Go"), (time(5, 0), "Standard")]

    async def async_download_cms(self, from_dt, to_dt):
        return FIXTURE.read_bytes(), "export.sm_data.xml.cms"

    def zone_resolver(self):
        """Day -> zones. One layout for the whole range (no scheduled change)."""
        return lambda _day: self.tariff_zones

    async def async_preload_holidays(self, years=None):
        return None

    def zone_day_types(self, first_day, last_day):
        return []

    def holidays_in_range(self, first_day, last_day):
        return []

    def zone_periods(self, first_day, last_day):
        return [
            {
                "valid_from": first_day.isoformat(),
                "zones": [
                    {"time": t.strftime("%H:%M"), "name": name}
                    for t, name in self.tariff_zones
                ],
            }
        ]


async def test_resolve_auto_detects_single_loaded_entry(hass: HomeAssistant):
    entry = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    sentinel = object()
    entry.runtime_data = sentinel
    assert _resolve_coordinator(hass, None) is sentinel


async def test_resolve_no_entry_raises(hass: HomeAssistant):
    with pytest.raises(ServiceValidationError):
        _resolve_coordinator(hass, None)


async def test_resolve_multiple_requires_device_id(hass: HomeAssistant):
    for _ in range(2):
        entry = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED)
        entry.add_to_hass(hass)
        entry.runtime_data = object()
    with pytest.raises(ServiceValidationError):
        _resolve_coordinator(hass, None)


async def test_resolve_unknown_device_id_raises(hass: HomeAssistant):
    with pytest.raises(ServiceValidationError):
        _resolve_coordinator(hass, "no-such-device")


async def test_run_export_writes_all_files(hass: HomeAssistant):
    from_dt = datetime(2026, 5, 15, 0, 0, 0)
    to_dt = datetime(2026, 5, 16, 0, 15, 0)
    resp = await run_export(
        hass,
        FakeCoordinator(),
        from_dt,
        to_dt,
        download_cms=True,
        do_csv=True,
        do_xlsx=True,
    )
    assert resp["reading_count"] == 5  # 3 import + 2 export from the CMS fixture
    assert resp["meter_id"] == "1lgz0072999211"
    assert set(resp["files"]) == {"cms", "csv", "xlsx"}
    assert len(resp["daily_summary"]) >= 1
    # Every link points at the authenticated view and carries a signature.
    for url in resp["files"].values():
        assert URL(url).path.startswith("/api/smgw_han/export/")
        assert "authSig" in URL(url).query
    assert resp["files_valid_until"]
    # The files are physically written under <config>/smgw_han_exports/<token>/
    # — outside www/, which Home Assistant would serve without authentication.
    # The token is read from this export's own link: the folder is shared with
    # other tests, so its first entry need not be ours.
    token = URL(resp["files"]["csv"]).parts[-2]
    folder = os.path.join(hass.config.config_dir, "smgw_han_exports", token)
    written = os.listdir(folder)
    assert any(f.endswith(".csv") for f in written)
    assert any(f.endswith(".xlsx") for f in written)
    assert any(f.endswith(".cms") for f in written)


async def test_run_export_without_files_omits_files_key(hass: HomeAssistant):
    from_dt = datetime(2026, 5, 15, 0, 0, 0)
    to_dt = datetime(2026, 5, 16, 0, 15, 0)
    resp = await run_export(
        hass,
        FakeCoordinator(),
        from_dt,
        to_dt,
        download_cms=False,
        do_csv=False,
        do_xlsx=False,
    )
    assert "files" not in resp
    assert resp["reading_count"] == 5
    assert resp["readings"]


async def test_build_links_markdown():
    # Explicit target="_blank" anchors (not markdown links) so a same-origin
    # export URL is not swallowed by HA's SPA router on left-click.
    md = build_links_markdown(
        {
            "cms": "http://h/a.cms",
            "csv": "http://h/a.csv",
            "xlsx": "http://h/a.xlsx",
        }
    )
    assert md == (
        '<a href="http://h/a.cms" target="_blank">CMS</a> · '
        '<a href="http://h/a.csv" target="_blank">CSV</a> · '
        '<a href="http://h/a.xlsx" target="_blank">Excel</a>'
    )
    assert build_links_markdown({}) == ""


def _loaded_entry(hass) -> None:
    entry = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    entry.runtime_data = FakeCoordinator()


async def test_service_posts_notification_with_links(hass: HomeAssistant):
    _loaded_entry(hass)
    async_setup_services(hass)
    with patch(NOTIFY) as mock_notify:
        await hass.services.async_call(
            DOMAIN,
            "export_period",
            {
                "period": "last_month",
                "download_cms": True,
                "write_csv": False,
                "write_xlsx": False,
            },
            blocking=True,
            return_response=True,
        )
    assert mock_notify.called
    message = mock_notify.call_args.args[1]
    assert 'target="_blank">CMS</a>' in message
    assert "Die Links sind bis " in message
    assert message.endswith(" Uhr gültig.")


async def test_service_no_notification_without_files(hass: HomeAssistant):
    _loaded_entry(hass)
    async_setup_services(hass)
    with patch(NOTIFY) as mock_notify:
        await hass.services.async_call(
            DOMAIN,
            "export_period",
            {
                "period": "last_month",
                "download_cms": False,
                "write_csv": False,
                "write_xlsx": False,
            },
            blocking=True,
            return_response=True,
        )
    assert not mock_notify.called


class RecordingCoordinator(FakeCoordinator):
    """Remembers the range it was asked for."""

    requested: tuple[datetime, datetime] | None = None

    async def async_download_cms(self, from_dt, to_dt):
        self.requested = (from_dt, to_dt)
        return await super().async_download_cms(from_dt, to_dt)


@pytest.mark.parametrize("utc_suffix", ["Z", "+00:00"])
async def test_export_readings_accepts_times_with_a_time_zone(
    hass: HomeAssistant, utc_suffix: str
):
    # Templates like {{ now() }} or {{ today_at('00:00') }} hand over times
    # with a time zone. Until 3.9.5 the range check compared them with a
    # naive "now" and the call failed with a TypeError.
    await hass.config.async_set_time_zone("Europe/Berlin")
    berlin = ZoneInfo("Europe/Berlin")
    day = dt_util.now().date() - timedelta(days=2)
    start = datetime.combine(day, time(0, 0), tzinfo=berlin)
    end = datetime.combine(day + timedelta(days=1), time(0, 15), tzinfo=berlin)
    coordinator = RecordingCoordinator()
    entry = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    entry.runtime_data = coordinator
    async_setup_services(hass)

    response = await hass.services.async_call(
        DOMAIN,
        "export_readings",
        {
            # The start in UTC, the end with its local offset.
            "from_datetime": (
                start.astimezone(UTC).replace(tzinfo=None).isoformat()
                + utc_suffix
            ),
            "to_datetime": end.isoformat(),
        },
        blocking=True,
        return_response=True,
    )

    assert response["reading_count"] == 5
    # The gateway gets the local wall-clock times, whatever zone came in.
    assert coordinator.requested == (
        datetime.combine(day, time(0, 0)),
        datetime.combine(day + timedelta(days=1), time(0, 15)),
    )


async def test_response_tells_the_repeated_autumn_hour_apart(
    hass: HomeAssistant,
):
    # On the autumn DST day 02:00-02:59 occurs twice: two readings of the same
    # register share the local "timestamp", their "timestamp_utc" differs.
    class AutumnCoordinator(FakeCoordinator):
        async def async_download_cms(self, from_dt, to_dt):
            return AUTUMN.read_bytes(), "export.sm_data.xml.cms"

    response = await run_export(
        hass,
        AutumnCoordinator(),
        datetime(2025, 10, 26, 0, 0, 0),
        datetime(2025, 10, 27, 0, 15, 0),
        download_cms=False,
        do_csv=False,
        do_xlsx=False,
    )

    readings = [r for r in response["readings"] if r["obis_code"] == OBIS_IMPORT]
    repeated = [r for r in readings if r["timestamp"] == "2025-10-26T02:30:01"]
    assert [r["timestamp_utc"] for r in repeated] == [
        "2025-10-26T00:30:01+00:00",  # first pass, summer time (2A)
        "2025-10-26T01:30:01+00:00",  # second pass, winter time (2B)
    ]
    assert len({r["timestamp_utc"] for r in readings}) == len(readings)


async def test_run_export_no_data_raises(hass: HomeAssistant):
    class EmptyCoordinator(FakeCoordinator):
        async def async_download_cms(self, from_dt, to_dt):
            return b"", None  # range entirely before the meter start

    with pytest.raises(ServiceValidationError):
        await run_export(
            hass,
            EmptyCoordinator(),
            datetime(2026, 5, 15, 0, 0, 0),
            datetime(2026, 5, 16, 0, 15, 0),
            download_cms=True,
            do_csv=False,
            do_xlsx=False,
        )


# ----------------------------------------------------------------------
# Device name in the export filenames
# ----------------------------------------------------------------------


def test_sanitize_transliterates_umlauts():
    """"Zähler Süd" must not become the unreadable "Z_hler_S_d"."""
    assert _sanitize("Zähler Süd") == "Zaehler_Sued"
    assert _sanitize("Großer Öltank") == "Grosser_Oeltank"
    assert _sanitize("Modul 3 SMGW") == "Modul_3_SMGW"


@pytest.mark.parametrize(
    ("device_name", "expected"),
    [
        (None, ""),
        ("", ""),
        ("   ", ""),
        ("Modul 3 SMGW", "_Modul_3_SMGW"),
        ("Zähler Süd", "_Zaehler_Sued"),
        # Truncated to the cap, and never left ending on a separator.
        ("A" * 40, "_" + "A" * DEVICE_NAME_MAX_CHARS),
        ("Sehr langer Geraetename ohne Ende", "_Sehr_langer_Geraetename"),
    ],
)
def test_device_suffix(device_name, expected):
    assert _device_suffix(device_name) == expected


def test_cms_name_keeps_the_gateway_naming():
    """The suffix goes before the extension, not after it."""
    assert _cms_name_with_device(
        "1lgz0072999211.sm_data.xml.cms", "_Modul_3_SMGW"
    ) == "1lgz0072999211_Modul_3_SMGW.sm_data.xml.cms"
    # No device name, or no gateway name: nothing changes.
    assert _cms_name_with_device("1lgz00.sm_data.xml.cms", "") == (
        "1lgz00.sm_data.xml.cms"
    )
    assert _cms_name_with_device(None, "_X") is None


async def test_export_filenames_carry_the_device_name(hass: HomeAssistant):
    """Two evaluations of one meter share the meter id, so only the device
    name tells their exports apart — in all three files, the gateway-named
    .cms included.

    Asserted on the returned download URLs rather than on the export
    directory: several tests in this module write into the same config dir,
    so picking a token folder off the filesystem picks an arbitrary one.
    """

    class NamedCoordinator(FakeCoordinator):
        device_name = "Modul 3 SMGW"

    resp = await run_export(
        hass,
        NamedCoordinator(),
        datetime(2026, 5, 15, 0, 0, 0),
        datetime(2026, 5, 16, 0, 15, 0),
        download_cms=True,
        do_csv=True,
        do_xlsx=True,
    )

    names = {
        kind: URL(url).name for kind, url in resp["files"].items()
    }
    assert set(names) == {"cms", "csv", "xlsx"}
    assert all("Modul_3_SMGW" in name for name in names.values()), names
    for kind in ("csv", "xlsx"):
        # The period still leads, so exports sort chronologically.
        assert names[kind].startswith("Zaehlerstaende_2026-05-15_000000")
        assert names[kind].endswith(f"_1lgz0072999211_Modul_3_SMGW.{kind}")
    # The gateway names the .cms itself; the suffix goes before the extension
    # so that naming stays recognisable.
    assert names["cms"] == "export_Modul_3_SMGW.sm_data.xml.cms"


async def test_export_filenames_unchanged_without_a_device_name(
    hass: HomeAssistant,
):
    """A single-device installation keeps exactly the filenames it had."""
    resp = await run_export(
        hass,
        FakeCoordinator(),
        datetime(2026, 5, 15, 0, 0, 0),
        datetime(2026, 5, 16, 0, 15, 0),
        download_cms=True,
        do_csv=True,
        do_xlsx=True,
    )

    names = {
        kind: URL(url).name for kind, url in resp["files"].items()
    }
    assert names["csv"] == (
        "Zaehlerstaende_2026-05-15_000000_bis_2026-05-16_001500"
        "_1lgz0072999211.csv"
    )
    assert names["cms"] == "export.sm_data.xml.cms"


async def test_workbook_names_the_signing_gateway_and_firmware(
    hass: HomeAssistant,
):
    class Signed(FakeCoordinator):
        firmware_version = "00950-34900"

        async def async_download_cms(self, from_dt, to_dt):
            return SIGNED.read_bytes(), "export.sm_data.xml.cms"

    resp = await run_export(
        hass,
        Signed(),
        datetime(2026, 3, 29, 0, 0, 0),
        datetime(2026, 3, 30, 0, 15, 0),
        download_cms=False,
        do_csv=False,
        do_xlsx=True,
    )
    token, name = URL(resp["files"]["xlsx"]).parts[-2:]
    path = os.path.join(hass.config.config_dir, "smgw_han_exports", token, name)
    lines = [
        str(c.value or "")
        for c in (await hass.async_add_executor_job(load_workbook, path))[
            "Definition"
        ]["A"]
    ]
    assert (
        "Gateway: EPPC0215990320    Firmware beim Export: 00950-34900" in lines
    )
    # Both numbers in upper case, like on their labels; the filename keeps the
    # gateway's lower case.
    assert any(line.startswith("Zähler: 1LGZ0072999211") for line in lines)
    assert "1lgz0072999211" in name
