"""Sensor platform for SMGW HAN integration."""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date as date_type, datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import (
    CONF_DEVICE_NAME,
    CONF_INSTANCE_ID,
    CONF_METER_ID,
    CONF_TARIFF_ZONES,
    CONF_TARIFF_ZONES_SATURDAY,
    CONF_TARIFF_ZONES_SUNDAY,
    DEFAULT_TARIFF_ZONES,
    DOMAIN,
    SENSOR_DAILY_CONSUMPTION_TOTAL,
    SENSOR_DAILY_FEEDIN_TOTAL,
    SENSOR_DATE,
    SENSOR_METER_CONSUMPTION_PREV_DAY_CLOSE,
    SENSOR_METER_FEEDIN_PREV_DAY_CLOSE,
    device_slug,
    feedin_switch_key,
    slot_key,
    switch_key,
)
from .day_rules import zone_slots
from . import SmgwConfigEntry
from .coordinator import SmgwCoordinator

DEFAULT_DEVICE_NAME = "PPC SMGW"

# unique_id suffixes of the config-dependent (dynamic) sensors, used to
# detect entities orphaned by a shrunk zone definition.
_SLOT_UID_RE = re.compile(r"_daily_consumption_slot_(\d+)$")
_SWITCH_UID_RE = re.compile(r"_meter_consumption_switch_(\d+)$")
_FEEDIN_SWITCH_UID_RE = re.compile(r"_meter_feedin_switch_(\d+)$")


@dataclass(frozen=True, kw_only=True)
class SmgwSensorEntityDescription(SensorEntityDescription):
    """Describe a SMGW HAN sensor."""

    data_key: str
    is_daily_value: bool = False
    # Filled for the dynamic per-zone / per-switch sensors, whose translated
    # names carry a {zone_name} / {index} placeholder.
    translation_placeholders: dict[str, str] | None = None


SENSOR_DESCRIPTIONS: tuple[SmgwSensorEntityDescription, ...] = (
    # --- Daily consumption values (for Energy Dashboard) ---
    SmgwSensorEntityDescription(
        key="daily_consumption_total",
        translation_key="daily_consumption_total",
        data_key=SENSOR_DAILY_CONSUMPTION_TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=4,
        is_daily_value=True,
        icon="mdi:home-lightning-bolt",
    ),
    SmgwSensorEntityDescription(
        key="daily_feedin_total",
        translation_key="daily_feedin_total",
        data_key=SENSOR_DAILY_FEEDIN_TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=4,
        is_daily_value=True,
        icon="mdi:solar-power",
    ),
    # --- Absolute meter readings (primary technical sensors) ---
    SmgwSensorEntityDescription(
        key="meter_consumption_prev_day_close",
        translation_key="meter_consumption_prev_day_close",
        data_key=SENSOR_METER_CONSUMPTION_PREV_DAY_CLOSE,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=4,
        icon="mdi:meter-electric",
    ),
    SmgwSensorEntityDescription(
        key="meter_feedin_prev_day_close",
        translation_key="meter_feedin_prev_day_close",
        data_key=SENSOR_METER_FEEDIN_PREV_DAY_CLOSE,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=4,
        icon="mdi:meter-electric-outline",
    ),
    # --- Date sensor (diagnostic, enabled by default) ---
    SmgwSensorEntityDescription(
        key="date",
        translation_key="date",
        data_key=SENSOR_DATE,
        device_class=SensorDeviceClass.DATE,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:calendar",
    ),
)


def _dynamic_descriptions(
    zones_config: list[dict[str, str]],
    *extra_zones_configs: list[dict[str, str]],
) -> list[SmgwSensorEntityDescription]:
    """Build the config-dependent sensor descriptions from the zone list.

    One daily-consumption sensor per distinct zone name (numbered by
    day_rules.zone_slots, so 2-zone installations keep slot_1/slot_2) and, per
    inner segment boundary, one absolute meter-reading sensor each for
    consumption (1.8.0) and feed-in (2.8.0).
    """
    descriptions: list[SmgwSensorEntityDescription] = []
    # The optional Saturday/Sunday layouts feed the SAME sensors by zone name,
    # so the sensor set covers every name of every layout.
    slots = zone_slots(zones_config, *extra_zones_configs)
    switch_count = max(
        len(zones) for zones in (zones_config, *extra_zones_configs)
    ) - 1
    for name, n in slots.items():
        descriptions.append(
            SmgwSensorEntityDescription(
                key=slot_key(n),
                translation_key="daily_consumption_zone",
                translation_placeholders={"zone_name": name},
                data_key=slot_key(n),
                native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                device_class=SensorDeviceClass.ENERGY,
                state_class=SensorStateClass.TOTAL,
                suggested_display_precision=4,
                is_daily_value=True,
                icon="mdi:home-lightning-bolt",
            )
        )
    for n in range(1, switch_count + 1):
        descriptions.append(
            SmgwSensorEntityDescription(
                key=switch_key(n),
                translation_key="meter_consumption_switch",
                translation_placeholders={"index": str(n)},
                data_key=switch_key(n),
                native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                device_class=SensorDeviceClass.ENERGY,
                state_class=SensorStateClass.TOTAL_INCREASING,
                suggested_display_precision=4,
                icon="mdi:meter-electric",
            )
        )
    # Feed-in counterpart, after the consumption switches so the existing
    # entities keep their order. Without 2.8.0 data (meter or HAN account
    # without feed-in) the value is None, i.e. "unknown" - never a made-up 0
    # on a TOTAL_INCREASING sensor.
    for n in range(1, switch_count + 1):
        descriptions.append(
            SmgwSensorEntityDescription(
                key=feedin_switch_key(n),
                translation_key="meter_feedin_switch",
                translation_placeholders={"index": str(n)},
                data_key=feedin_switch_key(n),
                native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                device_class=SensorDeviceClass.ENERGY,
                state_class=SensorStateClass.TOTAL_INCREASING,
                suggested_display_precision=4,
                icon="mdi:meter-electric-outline",
            )
        )
    return descriptions


def _remove_stale_dynamic_entities(
    hass: HomeAssistant,
    config_entry: SmgwConfigEntry,
    slot_numbers: Collection[int],
    switch_count: int,
) -> None:
    """Drop registry entries orphaned by a shrunk tariff-zone definition.

    Without this, reducing the zone count would leave dead slot_{n} /
    switch_{n} entities behind as permanently "unavailable".
    """
    registry = er.async_get(hass)
    for reg_entry in er.async_entries_for_config_entry(
        registry, config_entry.entry_id
    ):
        for pattern, allowed in (
            (_SLOT_UID_RE, slot_numbers),
            (_SWITCH_UID_RE, range(1, switch_count + 1)),
            (_FEEDIN_SWITCH_UID_RE, range(1, switch_count + 1)),
        ):
            match = pattern.search(reg_entry.unique_id)
            if match and int(match.group(1)) not in allowed:
                registry.async_remove(reg_entry.entity_id)


def _device_info(config_entry: SmgwConfigEntry) -> DeviceInfo:
    """The gateway device all entities of an entry belong to.

    No serial number here: it is the gateway id, which only the gateway's
    signature names. The coordinator writes it (and the firmware) into the
    device registry once known; leaving the key out keeps that value when
    the entities are set up again. Up to 3.9.2 it held the meter number,
    which now has its own entity (SmgwMeterNumberSensor).
    """
    instance_id = config_entry.data.get(CONF_INSTANCE_ID, 1)
    custom_name = (config_entry.data.get(CONF_DEVICE_NAME) or "").strip()
    return DeviceInfo(
        identifiers={(DOMAIN, device_slug(instance_id))},
        name=custom_name or DEFAULT_DEVICE_NAME,
        manufacturer="PPC",
        model="Smart Meter Gateway",
    )


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: SmgwConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up SMGW HAN sensors from a config entry."""
    coordinator: SmgwCoordinator = config_entry.runtime_data

    zones_config = config_entry.data.get(CONF_TARIFF_ZONES, DEFAULT_TARIFF_ZONES)
    saturday = config_entry.data.get(CONF_TARIFF_ZONES_SATURDAY) or []
    sunday = config_entry.data.get(CONF_TARIFF_ZONES_SUNDAY) or []
    dynamic = _dynamic_descriptions(zones_config, saturday, sunday)
    slot_numbers = zone_slots(zones_config, saturday, sunday).values()
    switch_count = max(len(zones_config), len(saturday), len(sunday)) - 1
    _remove_stale_dynamic_entities(
        hass, config_entry, slot_numbers, switch_count
    )

    entities: list[SensorEntity] = [
        SmgwSensor(coordinator, description, config_entry)
        for description in (*SENSOR_DESCRIPTIONS, *dynamic)
    ]
    entities.append(SmgwDeviceIdSensor(config_entry))
    entities.append(SmgwMeterNumberSensor(config_entry))

    async_add_entities(entities)


class SmgwSensor(CoordinatorEntity[SmgwCoordinator], SensorEntity):
    """Sensor for SMGW HAN daily meter values."""

    entity_description: SmgwSensorEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: SmgwCoordinator,
        description: SmgwSensorEntityDescription,
        config_entry: SmgwConfigEntry,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        if description.translation_placeholders is not None:
            # Dynamic sensors: the translated name carries a {zone_name} /
            # {index} placeholder filled from the user's zone definition.
            self._attr_translation_placeholders = (
                description.translation_placeholders
            )
        # Identity is stable per config entry and independent of physical meter
        # hardware. If the meter is replaced (new meter_id), entities remain
        # unchanged. The instance counter is assigned at entry creation and
        # reused if an entry is deleted and re-added, so historical statistics
        # carry over after a physical meter swap.
        instance_id = config_entry.data.get(CONF_INSTANCE_ID, 1)
        self._attr_unique_id = f"{device_slug(instance_id)}_{description.key}"
        self._attr_device_info = _device_info(config_entry)

    @property
    def native_value(self) -> Any:
        """Return the sensor value."""
        if self.coordinator.data is None:
            return None
        value = self.coordinator.data.get(self.entity_description.data_key)
        if (
            self.entity_description.device_class == SensorDeviceClass.DATE
            and isinstance(value, str)
        ):
            try:
                return date_type.fromisoformat(value)
            except ValueError:
                return None
        return value

    @property
    def last_reset(self) -> datetime | None:
        """Return the time when the sensor was last reset.

        For daily value sensors, this is midnight of the measured date.
        Returns timezone-aware datetime using HA's timezone.
        """
        if not self.entity_description.is_daily_value:
            return None
        if self.coordinator.data is None:
            return None
        date_str = self.coordinator.data.get(SENSOR_DATE)
        if date_str:
            naive = datetime.fromisoformat(date_str + "T00:00:00")
            return dt_util.as_local(
                naive.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
            )
        return None


class SmgwDeviceIdSensor(SensorEntity):
    """Diagnostic sensor exposing this device's internal device_id.

    Lets users copy the device id for the export services / dashboard tile
    when more than one SMGW is configured. Enabled by default but kept in the
    diagnostic category, so multi-SMGW users find it without hunting while it
    stays out of the way for single-SMGW setups (which never need it — the
    services auto-detect the only device).
    """

    _attr_has_entity_name = True
    _attr_translation_key = "device_id"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:identifier"

    def __init__(self, config_entry: SmgwConfigEntry) -> None:
        """Initialize the device-id sensor."""
        instance_id = config_entry.data.get(CONF_INSTANCE_ID, 1)
        self._attr_unique_id = f"{device_slug(instance_id)}_device_id"
        self._attr_device_info = _device_info(config_entry)

    async def async_added_to_hass(self) -> None:
        """Publish the device registry id once the entity is registered."""
        await super().async_added_to_hass()
        if self.registry_entry and self.registry_entry.device_id:
            self._attr_native_value = self.registry_entry.device_id
            self.async_write_ha_state()


class SmgwMeterNumberSensor(SensorEntity):
    """Diagnostic sensor with the number of the meter this entry reads.

    The device is the gateway; its serial number is the gateway id. The meter
    ("1lgz" + 10 digits) is a device of its own behind the gateway and changes
    on a meter swap, which this entity's history then shows.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "meter_number"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:meter-electric"

    def __init__(self, config_entry: SmgwConfigEntry) -> None:
        """Initialize the meter-number sensor."""
        instance_id = config_entry.data.get(CONF_INSTANCE_ID, 1)
        self._attr_unique_id = f"{device_slug(instance_id)}_meter_number"
        self._attr_device_info = _device_info(config_entry)
        # Upper case like on the meter's label; the gateway itself writes
        # it in lower case, and so does everything that matches it.
        self._attr_native_value = (
            config_entry.data.get(CONF_METER_ID) or ""
        ).upper() or None
