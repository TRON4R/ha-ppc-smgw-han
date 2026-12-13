"""The gateway id as the device's serial number, and the meter-number entity.

No page of the HAN interface shows the gateway id; only the signature of an
export names it. The nightly fetch therefore adds one 15-minute export to its
session while the id is unknown, and the coordinator puts the id on the
device page. Up to 3.9.2 that field held the meter number.
"""

from __future__ import annotations

import dataclasses
from datetime import date, datetime, time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from ha_testing import MockConfigEntry

from custom_components.smgw_han.const import (
    CONF_INSTANCE_ID,
    CONF_METER_ID,
    DOMAIN,
)
from custom_components.smgw_han.coordinator import SmgwCoordinator
from custom_components.smgw_han.sensor import (
    SmgwMeterNumberSensor,
    async_setup_entry,
)
from custom_components.smgw_han.smgw_client import SmgwClient, SmgwServerError

FIXTURES = Path(__file__).parent / "fixtures"
SIGNED = (FIXTURES / "cms_dst_spring_2026-03-29.xml.cms").read_bytes()
ZONES = [(time(0, 0), "Go"), (time(5, 0), "Standard")]
DAY = date(2026, 5, 15)  # the day showmetervalues_single.html covers


@pytest.fixture(autouse=True)
def _enable(enable_custom_integrations):
    yield


class DailyGateway(SmgwClient):
    """SmgwClient whose HTTP layer is an in-memory gateway for the daily fetch."""

    def __init__(self, *, export_error: Exception | None = None) -> None:
        super().__init__("https://gw.invalid/cgi-bin/hanservice.cgi", "u", "p")
        self.export_error = export_error
        self.actions: list[str] = []
        self.exports: list[tuple[str, str]] = []

    async def _login(self) -> str:
        self._token = "tkn"
        self._firmware = "00931-34864"
        return ""

    async def _logout(self) -> None:
        self._token = None

    async def _post(self, data: dict) -> str:
        action = data["action"]
        self.actions.append(action)
        if action == "meterform":
            return (FIXTURES / "meterform_single.html").read_text(encoding="utf-8")
        if action == "showMeterValuesForm":
            return (
                '<form name="input_metervalues">'
                '<input type="hidden" name="mid" value="values-mid"/></form>'
            )
        if action == "showMeterValues":
            return (FIXTURES / "showmetervalues_single.html").read_text(
                encoding="utf-8"
            )
        raise AssertionError(f"unexpected action {action}")

    async def _post_binary(self, data: dict, *, timeout=None):
        self.actions.append(data["action"])
        self.exports.append((data["from"], data["to"]))
        if self.export_error is not None:
            raise self.export_error
        return SIGNED, "x.sm_data.xml.cms"


async def test_nightly_fetch_reads_the_gateway_id_once():
    gateway = DailyGateway()
    data = await gateway.async_fetch_daily_data(DAY, ZONES)
    assert data.daily_import_total == pytest.approx(10.0)
    assert gateway.gateway_id == "EPPC0215990320"
    # Fifteen minutes of the fetched day, in the same session.
    assert gateway.exports == [("2026-05-15 00:00:00", "2026-05-15 00:15:00")]

    await gateway.async_fetch_daily_data(DAY, ZONES)
    assert len(gateway.exports) == 1  # known now: no further export
    await gateway.close()


async def test_a_failed_id_export_never_fails_the_nightly_fetch():
    gateway = DailyGateway(export_error=SmgwServerError("HTTP error: 500"))
    data = await gateway.async_fetch_daily_data(DAY, ZONES)
    assert data.daily_import_total == pytest.approx(10.0)
    assert gateway.gateway_id is None

    # The next night tries again.
    gateway.export_error = None
    await gateway.async_fetch_daily_data(DAY, ZONES)
    assert gateway.gateway_id == "EPPC0215990320"
    assert len(gateway.exports) == 2
    await gateway.close()


async def test_every_export_refreshes_the_gateway_id():
    gateway = DailyGateway()
    await gateway.async_download_cms(datetime(2026, 3, 29), datetime(2026, 3, 30))
    assert gateway.gateway_id == "EPPC0215990320"
    await gateway.close()


class _Client:
    """Client stub: what the last contact with the gateway reported."""

    firmware_version: str | None = None
    gateway_id: str | None = None

    async def close(self):
        pass


def _setup(hass: HomeAssistant, serial: str | None):
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_METER_ID: "1lgz0000000001", CONF_INSTANCE_ID: 1}
    )
    entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "smgw_meter1")},
        serial_number=serial,
    )
    client = _Client()
    return registry, device, client, SmgwCoordinator(hass, entry, client)


async def test_the_meter_number_left_by_3_9_2_is_cleared(hass: HomeAssistant):
    registry, device, _client, coord = _setup(hass, "1lgz0000000001")
    coord.async_note_gateway()
    # Empty rather than wrong until the gateway names itself.
    assert registry.async_get(device.id).serial_number is None
    assert coord.gateway_id is None


async def test_the_gateway_id_becomes_the_serial_number(hass: HomeAssistant):
    registry, device, client, coord = _setup(hass, "1lgz0000000001")
    client.gateway_id = "EPPC0000000001"
    client.firmware_version = "00931-34864"
    coord.async_note_gateway()
    device = registry.async_get(device.id)
    assert device.serial_number == "EPPC0000000001"
    assert device.sw_version == "00931-34864"

    # After a restart the client knows nothing yet: the device page keeps the
    # id, and the coordinator reads it back from there.
    client.gateway_id = None
    client.firmware_version = None
    coord.async_note_gateway()
    assert registry.async_get(device.id).serial_number == "EPPC0000000001"
    assert coord.gateway_id == "EPPC0000000001"

    # A swapped gateway names itself with the next signed answer.
    client.gateway_id = "EPPC0000000002"
    coord.async_note_gateway()
    assert registry.async_get(device.id).serial_number == "EPPC0000000002"


async def test_meter_number_has_its_own_entity(hass: HomeAssistant):
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_METER_ID: "1lgz0000000001", CONF_INSTANCE_ID: 2}
    )
    entry.add_to_hass(hass)
    entry.runtime_data = MagicMock()
    added = []
    await async_setup_entry(hass, entry, added.extend)

    meter = [e for e in added if isinstance(e, SmgwMeterNumberSensor)]
    assert len(meter) == 1
    assert meter[0].unique_id == "smgw_meter2_meter_number"
    assert meter[0].native_value == "1LGZ0000000001"  # as on the label
    # No entity sets a serial number any more: the coordinator owns it.
    assert not any(_sets_serial_number(e.device_info) for e in added)


def _sets_serial_number(device_info) -> bool:
    """Whether a device info sets the serial number.

    DeviceInfo is a TypedDict up to HA 2026.11 (the minimum HA still has it)
    and a dataclass since 2026.12, where `key in device_info` is deprecated:
    an unset field there holds its default, the Undefined sentinel.
    """
    if isinstance(device_info, dict):
        return "serial_number" in device_info
    field = next(
        f for f in dataclasses.fields(device_info) if f.name == "serial_number"
    )
    return device_info.serial_number is not field.default


async def test_device_lookup_avoids_the_deprecated_registry_call(
    hass: HomeAssistant,
):
    # async_get_device(identifiers=...) is deprecated and stops working in
    # Home Assistant 2027.8; the lookup must find the device without it.
    registry, device, client, coord = _setup(hass, None)
    client.gateway_id = "EPPC0000000001"
    with patch.object(
        dr.DeviceRegistry,
        "async_get_device",
        side_effect=AssertionError("deprecated lookup used"),
    ):
        coord.async_note_gateway()
        assert coord.gateway_id == "EPPC0000000001"
    assert registry.async_get(device.id).serial_number == "EPPC0000000001"


async def test_device_lookup_ignores_other_entries_devices(hass: HomeAssistant):
    # The same identifier on another entry's device must not be touched.
    registry, device, client, coord = _setup(hass, None)
    other = MockConfigEntry(domain=DOMAIN, data={CONF_INSTANCE_ID: 1})
    other.add_to_hass(hass)
    foreign = registry.async_get_or_create(
        config_entry_id=other.entry_id, identifiers={(DOMAIN, "smgw_meter9")}
    )
    client.gateway_id = "EPPC0000000001"
    coord.async_note_gateway()
    assert registry.async_get(device.id).serial_number == "EPPC0000000001"
    assert registry.async_get(foreign.id).serial_number is None
