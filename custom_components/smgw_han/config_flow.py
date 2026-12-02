"""Config flow for SMGW HAN integration."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime
from typing import Any

import voluptuous as vol

from homeassistant.components import persistent_notification
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.selector import (
    BooleanSelector,
    DateSelector,
    DateTimeSelector,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
    TimeSelector,
    TimeSelectorConfig,
)
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_DOWNLOAD_CMS,
    ATTR_FROM_DATETIME,
    ATTR_PERIOD,
    ATTR_TO_DATETIME,
    ATTR_WRITE_CSV,
    ATTR_WRITE_XLSX,
    CONF_DEVICE_NAME,
    CONF_HOLIDAYS,
    CONF_INSTANCE_ID,
    CONF_METER_ID,
    CONF_PASSWORD,
    CONF_TARIFF_ZONES,
    CONF_TARIFF_ZONES_SATURDAY,
    CONF_TARIFF_ZONES_SUNDAY,
    CONF_UPDATE_TIME,
    CONF_URL,
    CONF_WEEKEND_OVERRIDE,
    CONF_SCHEDULE_DISCARD,
    CONF_SCHEDULE_VALID_FROM,
    CONF_USERNAME,
    CONF_VIEW_ID,
    CONF_ZONE_SCHEDULE,
    DEFAULT_TARIFF_ZONES,
    DEFAULT_UPDATE_TIME,
    DEFAULT_URL,
    DOMAIN,
    HOLIDAY_STATES,
    HOLIDAYS_NATIONAL,
    HOLIDAYS_OFF,
    TARIFF_TEMPLATE_WEEKEND,
    TARIFF_TEMPLATE_CUSTOM,
    TARIFF_TEMPLATE_FLAT,
    TARIFF_TEMPLATE_GO,
    TARIFF_TEMPLATE_HEAT,
    TARIFF_TEMPLATES,
    TARIFF_TEMPLATES_DAY_TYPES,
    ZONE_NAME,
    ZONE_TIME,
)
from . import day_rules, gateway_lock, zone_schedule
from .coordinator import meter_issue_id
from .downloads import valid_until_label
from .log_export import LOG_PERIOD_PRESETS, log_period_range, run_log_export
from .services import (
    PERIOD_PRESETS,
    _period_range,
    _validate_range,
    build_links_markdown,
    data_from_label,
    export_summary,
    run_export,
    validity_note,
)
from .smgw_client import (
    SmgwAuthError,
    SmgwClient,
    SmgwConnectionError,
    SmgwParseError,
)

_LOGGER = logging.getLogger(__name__)

# Export failures with a message of their own in the dialog (options.error);
# any other failure shows the generic "export_failed".
_EXPORT_FORM_ERRORS = frozenset(
    {
        "cms_download_timeout",
        "cms_part_failed",
        "cms_part_timeout",
        "cms_part_no_data",
    }
)

# One tariff-zone entry as typed by the user: "HH:MM Zonenname"
# (time, whitespace, then the zone name = everything after the first blank).
_ZONE_ENTRY_RE = re.compile(r"^(\d{1,2}):(\d{2})\s+(\S.*)$")

# Minutes allowed for switch times: the SMGW records on a 15-minute grid and
# boundary readings are resolved with a +/- 7 minute tolerance.
_ZONE_MINUTES = (0, 15, 30, 45)


class ZoneDefinitionError(ValueError):
    """A tariff-zone entry list failed validation.

    ``error_key`` matches an ``options.error`` / ``config.error`` translation
    key so the form can show a localized message at the field.
    """

    def __init__(self, error_key: str) -> None:
        super().__init__(error_key)
        self.error_key = error_key


def _parse_tariff_zones(entries: list[str]) -> list[dict[str, str]]:
    """Parse and validate the "HH:MM Zonenname" chip entries.

    Returns the JSON shape stored in the config entry
    (``[{"time": "HH:MM", "name": ...}, ...]``). Raises
    :class:`ZoneDefinitionError` on the first violated rule: at least one
    entry, each entry "HH:MM Name", minutes on the 15-minute grid, the first
    entry at 00:00, times strictly ascending. A single entry is a valid
    single-rate tariff: one zone for the whole day, no switch point.
    """
    if not entries:
        raise ZoneDefinitionError("zone_too_few")
    zones: list[dict[str, str]] = []
    prev: tuple[int, int] | None = None
    for raw in entries:
        match = _ZONE_ENTRY_RE.match(raw.strip())
        if not match:
            raise ZoneDefinitionError("invalid_zone_entry")
        hour, minute = int(match[1]), int(match[2])
        if hour > 23 or minute > 59:
            raise ZoneDefinitionError("invalid_zone_entry")
        if minute not in _ZONE_MINUTES:
            raise ZoneDefinitionError("zone_minute_grid")
        if prev is None and (hour, minute) != (0, 0):
            raise ZoneDefinitionError("zone_first_not_midnight")
        if prev is not None and (hour, minute) <= prev:
            raise ZoneDefinitionError("zone_times_not_ascending")
        prev = (hour, minute)
        zones.append(
            {ZONE_TIME: f"{hour:02d}:{minute:02d}", ZONE_NAME: match[3].strip()}
        )
    return zones


def _parse_optional_tariff_zones(entries: list[str]) -> list[dict[str, str]]:
    """Like :func:`_parse_tariff_zones`, but an empty list is allowed.

    Used for the Saturday/Sunday override fields: leaving one empty is valid
    and means "fall back to the Mon-Fri zones" (see
    :func:`day_rules.zones_for_day`), not a validation error.
    """
    # A chip that was cleared but not removed arrives as "": it means "empty".
    entries = [entry for entry in entries if entry and entry.strip()]
    if not entries:
        return []
    return _parse_tariff_zones(entries)


# Private marker passed from the "different times at the weekend" step back
# into the form step that opened it: the rules were collected, carry on. It is
# never part of a schema and never stored.
_DAY_RULES_DONE = "_day_rules_done"


def _no_day_rules() -> dict[str, Any]:
    """Stored form of "Saturday, Sunday and holidays like Mon-Fri"."""
    return {
        CONF_TARIFF_ZONES_SATURDAY: [],
        CONF_TARIFF_ZONES_SUNDAY: [],
        CONF_HOLIDAYS: HOLIDAYS_OFF,
    }


def _has_day_rules(d: dict[str, Any]) -> bool:
    """True if form data / entry data carries any Saturday/Sunday/holiday rule."""
    return bool(
        d.get(CONF_TARIFF_ZONES_SATURDAY)
        or d.get(CONF_TARIFF_ZONES_SUNDAY)
        or day_rules.holiday_mode(d) != HOLIDAYS_OFF
    )


def _rules_for_schedule(rules: dict[str, Any]) -> dict[str, Any]:
    """Form/entry rule keys -> the keys a schedule entry stores them under."""
    return {
        zone_schedule.SATURDAY: rules.get(CONF_TARIFF_ZONES_SATURDAY) or [],
        zone_schedule.SUNDAY: rules.get(CONF_TARIFF_ZONES_SUNDAY) or [],
        zone_schedule.HOLIDAYS: day_rules.holiday_mode(rules),
    }


def _rules_from_schedule(item: dict[str, Any]) -> dict[str, Any]:
    """A schedule entry's day-type rules as form/entry keys (inverse)."""
    return {
        CONF_TARIFF_ZONES_SATURDAY: item.get(zone_schedule.SATURDAY) or [],
        CONF_TARIFF_ZONES_SUNDAY: item.get(zone_schedule.SUNDAY) or [],
        CONF_HOLIDAYS: day_rules.normalize_holiday_mode(
            item.get(zone_schedule.HOLIDAYS)
        ),
    }


def _pending_layout(
    entry_data: Any, pending: dict[str, Any]
) -> dict[str, Any]:
    """The full layout that a pending schedule entry will bring."""
    return zone_schedule.layout_for_day(
        entry_data.get(CONF_ZONE_SCHEDULE),
        day_rules.entry_layout(entry_data),
        date.fromisoformat(pending[zone_schedule.VALID_FROM]),
    )


def _read_day_rules(
    user_input: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, str]]:
    """Validate the day-type step: (rules to store, errors by field)."""
    rules: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for key in (CONF_TARIFF_ZONES_SATURDAY, CONF_TARIFF_ZONES_SUNDAY):
        try:
            rules[key] = _parse_optional_tariff_zones(user_input.get(key, []))
        except ZoneDefinitionError as err:
            errors[key] = err.error_key
    rules[CONF_HOLIDAYS] = day_rules.normalize_holiday_mode(
        user_input.get(CONF_HOLIDAYS)
    )
    # Holidays use the Sunday zones, so without any the selection would only
    # turn a Saturday holiday into a Monday-to-Friday day: never what is meant.
    if (
        rules[CONF_HOLIDAYS] != HOLIDAYS_OFF
        and CONF_TARIFF_ZONES_SUNDAY not in errors
        and not rules.get(CONF_TARIFF_ZONES_SUNDAY)
    ):
        errors[CONF_HOLIDAYS] = "holidays_need_sunday"
    return rules, errors


def _day_rules_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    """Schema of the "different times for Saturday, Sunday and holidays" step.

    The stored values are only *suggested*, never ``default=``: with a default
    the frontend omits an emptied field, voluptuous then puts the OLD value
    back and a list could never be cleared again.
    """
    d = defaults or {}
    return vol.Schema(
        {
            vol.Optional(
                CONF_TARIFF_ZONES_SATURDAY,
                description={
                    "suggested_value": _format_tariff_zones(
                        d.get(CONF_TARIFF_ZONES_SATURDAY) or []
                    )
                },
            ): TextSelector(TextSelectorConfig(multiple=True)),
            vol.Optional(
                CONF_TARIFF_ZONES_SUNDAY,
                description={
                    "suggested_value": _format_tariff_zones(
                        d.get(CONF_TARIFF_ZONES_SUNDAY) or []
                    )
                },
            ): TextSelector(TextSelectorConfig(multiple=True)),
            vol.Optional(
                CONF_HOLIDAYS,
                description={"suggested_value": day_rules.holiday_mode(d)},
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[HOLIDAYS_OFF, HOLIDAYS_NATIONAL, *HOLIDAY_STATES],
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key="holiday_mode",
                )
            ),
        }
    )


def _format_tariff_zones(zones: list[Any]) -> list[str]:
    """Format stored zones back into "HH:MM Zonenname" chip strings.

    Tolerates already-formatted strings (a re-shown form after a validation
    error passes the raw user input back in as the default).
    """
    return [
        zone if isinstance(zone, str) else f"{zone[ZONE_TIME]} {zone[ZONE_NAME]}"
        for zone in zones
    ]


def _build_schema(
    defaults: dict[str, Any] | None = None,
) -> vol.Schema:
    """Build the data schema with optional defaults."""
    d = defaults or {}
    return vol.Schema(
        {
            vol.Required(
                CONF_URL, default=d.get(CONF_URL, DEFAULT_URL)
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
            vol.Required(
                CONF_USERNAME, default=d.get(CONF_USERNAME, "")
            ): TextSelector(
                TextSelectorConfig(autocomplete="username")
            ),
            vol.Required(
                CONF_PASSWORD, default=d.get(CONF_PASSWORD, "")
            ): TextSelector(
                TextSelectorConfig(
                    type=TextSelectorType.PASSWORD,
                    autocomplete="current-password",
                )
            ),
            vol.Required(
                CONF_TARIFF_ZONES,
                default=_format_tariff_zones(
                    d.get(CONF_TARIFF_ZONES, DEFAULT_TARIFF_ZONES)
                ),
            ): TextSelector(TextSelectorConfig(multiple=True)),
            # Opens an extra step for the Saturday / Sunday / holiday rules,
            # so the main form stays as short as it is for a plain tariff.
            vol.Optional(
                CONF_WEEKEND_OVERRIDE,
                default=d.get(CONF_WEEKEND_OVERRIDE, _has_day_rules(d)),
            ): BooleanSelector(),
            vol.Optional(
                CONF_UPDATE_TIME,
                default=d.get(CONF_UPDATE_TIME, DEFAULT_UPDATE_TIME),
            ): TimeSelector(TimeSelectorConfig()),
            vol.Optional(
                CONF_DEVICE_NAME,
                default=d.get(CONF_DEVICE_NAME, ""),
            ): TextSelector(TextSelectorConfig()),
        }
    )


def _parse_schedule_date(value: Any) -> date | None:
    """Parse the DateSelector's value; None when it is missing or malformed."""
    if isinstance(value, date):
        return value
    if not value:
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def _next_instance_id(used: set[int]) -> int:
    """Return the smallest positive integer not already in use."""
    n = 1
    while n in used:
        n += 1
    return n


def _expected_unique_id(data: dict[str, Any]) -> str:
    """The config-entry unique id implied by meter id + username (+ view id).

    The unique id is the duplicate guard (one entry per physical meter + login
    + evaluation). It is written once at setup but the settings and reauth
    flows can change the meter id (hardware swap) or username afterwards, so
    both re-sync it to this.

    An additional evaluation of an already configured meter carries a view id
    and appends ":viewN". The primary entry has no view id, so its unique id
    is unchanged from pre-3.4 versions and needs no migration.
    """
    base = f"{data[CONF_METER_ID]}:{data[CONF_USERNAME]}"
    view_id = data.get(CONF_VIEW_ID)
    return base if not view_id else f"{base}:view{view_id}"


def _entries_for_meter_login(
    hass: HomeAssistant, meter_id: str, username: str
) -> list[ConfigEntry]:
    """Configured entries reading the same physical meter with the same login.

    Matches on the entry data, not on the unique id, because an additional
    evaluation carries a ":viewN" suffix there.
    """
    return [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.data.get(CONF_METER_ID) == meter_id
        and entry.data.get(CONF_USERNAME) == username
    ]


def _next_view_id(existing: list[ConfigEntry]) -> int:
    """Lowest free view id (>= 2) among entries of one meter + login.

    The primary entry counts as view 1 even though it stores no view id, so
    the first additional evaluation becomes 2. Deleting an evaluation frees
    its number for the next one.
    """
    used = {entry.data.get(CONF_VIEW_ID, 1) for entry in existing}
    n = 2
    while n in used:
        n += 1
    return n


def _unique_id_collision(
    hass: HomeAssistant, unique_id: str, exclude_entry_id: str
) -> bool:
    """True if another configured entry already uses ``unique_id``.

    Guards the re-sync so it can never create a duplicate identity that the
    config flow's ``_abort_if_unique_id_configured`` would normally prevent.
    """
    return any(
        entry.unique_id == unique_id and entry.entry_id != exclude_entry_id
        for entry in hass.config_entries.async_entries(DOMAIN)
    )


class SmgwConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for SMGW HAN."""

    # Version 2 (v3.0.0): the single tariff switch time (hour/minute) became
    # the ordered tariff-zone list CONF_TARIFF_ZONES. Migration lives in
    # __init__.async_migrate_entry.
    VERSION = 2

    def __init__(self) -> None:
        """Initialize the flow."""
        # Carry-over from async_step_credentials to async_step_select_meter
        # when the SMGW exposes multiple meters in its dropdown.
        self._pending_user_input: dict[str, Any] | None = None
        self._available_meter_ids: list[str] = []
        # Carry-over into async_step_confirm_additional_view when the chosen
        # meter + login is already configured.
        self._pending_meter_id: str | None = None
        self._existing_views: list[ConfigEntry] = []
        # Zone definition picked from a template menu; only ever used to
        # prefill the (editable) form, never stored without confirmation.
        self._template_zones: list[dict[str, str]] = DEFAULT_TARIFF_ZONES
        # Saturday/Sunday counterparts; empty means "no override" (falls back
        # to _template_zones), matching the stored-config default.
        self._template_zones_saturday: list[dict[str, str]] = []
        self._template_zones_sunday: list[dict[str, str]] = []
        # The credentials form while the day-type step runs, and what that
        # step collected (to prefill it again if it is shown a second time).
        self._pending_credentials: dict[str, Any] = {}
        self._rules_prefill: dict[str, Any] | None = None

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> SmgwOptionsFlow:
        """Get the options flow for this handler."""
        return SmgwOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer tariff templates before asking for credentials.

        Rendered as buttons by Home Assistant; picking one only prefills the
        editable zone field in the next step.
        """
        return self.async_show_menu(
            step_id="user",
            menu_options=[
                "tariff_go",
                "tariff_heat",
                "tariff_flat",
                "tariff_weekend",
                "tariff_custom",
            ],
        )

    async def async_step_tariff_go(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Prefill the Octopus Go / Intelligent Octopus Go windows."""
        self._template_zones = TARIFF_TEMPLATES[TARIFF_TEMPLATE_GO]
        self._template_zones_saturday = []
        self._template_zones_sunday = []
        return await self.async_step_credentials()

    async def async_step_tariff_weekend(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Prefill HT/NT windows with a different weekend (example times)."""
        tpl = TARIFF_TEMPLATES_DAY_TYPES[TARIFF_TEMPLATE_WEEKEND]
        self._template_zones = tpl[CONF_TARIFF_ZONES]
        self._template_zones_saturday = tpl[CONF_TARIFF_ZONES_SATURDAY]
        self._template_zones_sunday = tpl[CONF_TARIFF_ZONES_SUNDAY]
        return await self.async_step_credentials()

    async def async_step_tariff_heat(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Prefill the Octopus Heat windows."""
        self._template_zones = TARIFF_TEMPLATES[TARIFF_TEMPLATE_HEAT]
        self._template_zones_saturday = []
        self._template_zones_sunday = []
        return await self.async_step_credentials()

    async def async_step_tariff_flat(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Prefill the single zone of a one-price tariff."""
        self._template_zones = TARIFF_TEMPLATES[TARIFF_TEMPLATE_FLAT]
        self._template_zones_saturday = []
        self._template_zones_sunday = []
        return await self.async_step_credentials()

    async def async_step_tariff_custom(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Prefill the neutral two-zone default for any other tariff."""
        self._template_zones = TARIFF_TEMPLATES[TARIFF_TEMPLATE_CUSTOM]
        self._template_zones_saturday = []
        self._template_zones_sunday = []
        return await self.async_step_credentials()

    async def async_step_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect credentials and the (template-prefilled) tariff zones."""
        errors: dict[str, str] = {}

        if user_input is not None:
            raw = dict(user_input)
            rules_done = bool(user_input.pop(_DAY_RULES_DONE, False))
            ticked = bool(user_input.pop(CONF_WEEKEND_OVERRIDE, False))
            # Validate the tariff-zone definition first (pure local check) so
            # a malformed entry never triggers a needless SMGW round trip.
            try:
                user_input[CONF_TARIFF_ZONES] = _parse_tariff_zones(
                    user_input.get(CONF_TARIFF_ZONES, [])
                )
            except ZoneDefinitionError as err:
                errors[CONF_TARIFF_ZONES] = err.error_key

            if not errors and ticked and not rules_done:
                # Saturday / Sunday / holiday rules have their own step; it
                # hands the completed form back to this one.
                self._pending_credentials = raw
                return await self.async_step_day_rules()
            if not ticked:
                user_input.update(_no_day_rules())

            device_info = None
            if not errors:
                client = SmgwClient(
                    base_url=user_input[CONF_URL],
                    username=user_input[CONF_USERNAME],
                    password=user_input[CONF_PASSWORD],
                    lock=gateway_lock(
                        self.hass,
                        user_input[CONF_URL],
                        user_input[CONF_USERNAME],
                    ),
                )

                try:
                    device_info = (
                        await client.async_validate_and_get_device_info()
                    )
                except SmgwAuthError:
                    errors["base"] = "invalid_auth"
                except SmgwConnectionError:
                    errors["base"] = "cannot_connect"
                except SmgwParseError as err:
                    _LOGGER.error("SMGW validation failed: %s", err)
                    errors["base"] = "parse_error"
                except Exception:
                    _LOGGER.exception("Unexpected error during connection test")
                    errors["base"] = "unknown"
                finally:
                    await client.close()

            if not errors and device_info is not None:
                if len(device_info.available_meter_ids) > 1:
                    # SMGW exposes multiple meters in its dropdown (e.g.
                    # Modul-2 installation with separate import and PV
                    # meters). Defer entry creation to a meter-selection
                    # step so the user can pick which one this entry shall
                    # represent.
                    self._pending_user_input = user_input
                    self._available_meter_ids = (
                        device_info.available_meter_ids
                    )
                    return await self.async_step_select_meter()

                return await self._create_entry_for_meter(
                    user_input, device_info.meter_id
                )

        return self.async_show_form(
            step_id="credentials",
            # Re-shown forms keep what the user typed (chips are painful to
            # re-enter); a fresh form gets the zones of the chosen template.
            data_schema=_build_schema(
                {**user_input, CONF_WEEKEND_OVERRIDE: ticked}
                if user_input is not None
                else {
                    CONF_TARIFF_ZONES: self._template_zones,
                    CONF_TARIFF_ZONES_SATURDAY: self._template_zones_saturday,
                    CONF_TARIFF_ZONES_SUNDAY: self._template_zones_sunday,
                }
            ),
            errors=errors,
        )

    async def async_step_day_rules(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Different times for Saturday, Sunday and public holidays.

        Only reached when the checkbox of the credentials form is ticked, so
        a plain Octopus setup never sees these fields.
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            rules, errors = _read_day_rules(user_input)
            if not errors:
                self._rules_prefill = rules
                return await self.async_step_credentials(
                    {
                        **self._pending_credentials,
                        **rules,
                        CONF_WEEKEND_OVERRIDE: True,
                        _DAY_RULES_DONE: True,
                    }
                )
        prefill = user_input
        if prefill is None:
            prefill = self._rules_prefill or {
                CONF_TARIFF_ZONES_SATURDAY: self._template_zones_saturday,
                CONF_TARIFF_ZONES_SUNDAY: self._template_zones_sunday,
            }
        return self.async_show_form(
            step_id="day_rules",
            data_schema=_day_rules_schema(prefill),
            errors=errors,
        )

    async def async_step_select_meter(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user pick one meter from a multi-meter SMGW."""
        errors: dict[str, str] = {}

        if user_input is not None and self._pending_user_input is not None:
            selected = user_input[CONF_METER_ID]
            return await self._create_entry_for_meter(
                self._pending_user_input, selected
            )

        meter_options = [
            {"value": meter_id, "label": meter_id}
            for meter_id in self._available_meter_ids
        ]

        return self.async_show_form(
            step_id="select_meter",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_METER_ID,
                        default=self._available_meter_ids[0],
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=meter_options,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
            errors=errors,
        )

    async def _create_entry_for_meter(
        self, user_input: dict[str, Any], meter_id: str
    ) -> ConfigFlowResult:
        """Finalize a config entry for the given (verified) meter id.

        A meter + login that is already configured is not an error: the same
        readings can be evaluated a second time with different tariff zones
        (supplier windows vs. grid-operator windows, e.g. section 14a EnWG
        module 3). That case goes through an explicit confirmation step, so an
        accidental re-add is still caught.
        """
        existing = _entries_for_meter_login(
            self.hass, meter_id, user_input[CONF_USERNAME]
        )
        if existing:
            self._pending_user_input = user_input
            self._pending_meter_id = meter_id
            self._existing_views = existing
            return await self.async_step_confirm_additional_view()

        return await self._finalize_entry(user_input, meter_id, view_id=None)

    async def async_step_confirm_additional_view(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm a second evaluation of an already configured meter.

        Submitting the form is the confirmation; closing the dialog cancels.
        The device name is offered again here because Home Assistant would
        otherwise only number the two identical devices ("PPC SMGW 2").
        """
        if self._pending_user_input is None or self._pending_meter_id is None:
            return self.async_abort(reason="already_configured")

        if user_input is not None:
            pending = {**self._pending_user_input}
            device_name = (user_input.get(CONF_DEVICE_NAME) or "").strip()
            if device_name:
                pending[CONF_DEVICE_NAME] = device_name
            return await self._finalize_entry(
                pending,
                self._pending_meter_id,
                view_id=_next_view_id(self._existing_views),
            )

        return self.async_show_form(
            step_id="confirm_additional_view",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_DEVICE_NAME,
                        default=self._pending_user_input.get(
                            CONF_DEVICE_NAME, ""
                        ),
                    ): TextSelector(TextSelectorConfig()),
                }
            ),
            description_placeholders={
                "meter_id": self._pending_meter_id,
                "existing": ", ".join(
                    entry.title for entry in self._existing_views
                ),
            },
        )

    async def _finalize_entry(
        self,
        user_input: dict[str, Any],
        meter_id: str,
        view_id: int | None,
    ) -> ConfigFlowResult:
        """Create the config entry for a verified meter id."""
        data = {**user_input, CONF_METER_ID: meter_id}
        if view_id is not None:
            data[CONF_VIEW_ID] = view_id

        # Unique id combines meter id, username and — for an additional
        # evaluation — the view id, so:
        #  - the same physical SMGW can be added once per distinct login
        #    (separate credentials for grid import vs. feed-in),
        #  - a single SMGW with multiple meters in its dropdown can be added
        #    once per meter (same username, different meter id), and
        #  - one meter + login can carry several evaluations with different
        #    tariff zones.
        # Reached only after the confirmation step for an existing meter, so
        # this abort is the guard against a double submit or a racing flow.
        await self.async_set_unique_id(_expected_unique_id(data))
        self._abort_if_unique_id_configured()

        # Assign the lowest free positive integer as instance id.
        # Existing entries from pre-2.0 installations are treated as
        # instance 1 (matches their historical hardcoded slug).
        used_ids = {
            entry.data.get(CONF_INSTANCE_ID, 1)
            for entry in self._async_current_entries()
        }
        data[CONF_INSTANCE_ID] = _next_instance_id(used_ids)

        # Normalize empty device name to absent so sensor falls back to default.
        if not data.get(CONF_DEVICE_NAME, "").strip():
            data.pop(CONF_DEVICE_NAME, None)

        host = SmgwClient.parse_host_from_url(data[CONF_URL])
        title = f"PPC SMGW ({host})"
        if view_id is not None:
            # Keeps the entry list readable when one meter carries several
            # evaluations. Language-neutral on purpose — the entry title is
            # built in code, not translated.
            title = f"{title} #{view_id}"
        return self.async_create_entry(
            title=title,
            data=data,
        )

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """Handle reauth trigger."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reauth credential input."""
        errors: dict[str, str] = {}
        reauth_entry = self._get_reauth_entry()

        if user_input is not None:
            new_data = {**reauth_entry.data, **user_input}

            client = SmgwClient(
                base_url=new_data[CONF_URL],
                username=new_data[CONF_USERNAME],
                password=new_data[CONF_PASSWORD],
                lock=gateway_lock(
                    self.hass, new_data[CONF_URL], new_data[CONF_USERNAME]
                ),
            )

            try:
                await client.async_validate_and_get_device_info()
            except SmgwAuthError:
                errors["base"] = "invalid_auth"
            except SmgwConnectionError:
                errors["base"] = "cannot_connect"
            except SmgwParseError as err:
                _LOGGER.error("SMGW reauth validation failed: %s", err)
                errors["base"] = "unknown"
            except Exception:
                _LOGGER.exception("Unexpected error during reauth")
                errors["base"] = "unknown"
            finally:
                await client.close()

            if not errors:
                # Reauth can change the username, which is part of the unique
                # id (meter:username). Re-sync it unless another entry already
                # claims that identity.
                new_unique_id = _expected_unique_id(new_data)
                if new_unique_id != reauth_entry.unique_id and (
                    _unique_id_collision(
                        self.hass, new_unique_id, reauth_entry.entry_id
                    )
                ):
                    errors["base"] = "duplicate_login"
                else:
                    return self.async_update_reload_and_abort(
                        reauth_entry,
                        data_updates=user_input,
                        unique_id=new_unique_id,
                    )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_USERNAME,
                        default=reauth_entry.data.get(CONF_USERNAME, ""),
                    ): TextSelector(
                        TextSelectorConfig(autocomplete="username")
                    ),
                    vol.Required(
                        CONF_PASSWORD,
                    ): TextSelector(
                        TextSelectorConfig(
                            type=TextSelectorType.PASSWORD,
                            autocomplete="current-password",
                        )
                    ),
                }
            ),
            errors=errors,
        )


class SmgwOptionsFlow(OptionsFlow):
    """Handle options flow for SMGW HAN."""

    def __init__(self) -> None:
        """Initialize the options flow."""
        # Carries the step-1 export choices over to the step-2 date form.
        self._export_input: dict[str, Any] = {}
        self._export_from: datetime | None = None
        self._export_to: datetime | None = None
        # Meter export: the running download (progress step) and its
        # outcome, like the log export below. The error placeholders name
        # the part that failed when a long range was fetched in parts.
        self._export_task: asyncio.Task[dict[str, Any]] | None = None
        self._export_result: dict[str, Any] | None = None
        self._export_error: str | None = None
        self._export_error_placeholders: dict[str, str] = {}
        # Zones from a template menu; prefills the settings form for review.
        # None means "keep the stored zones" (the normal settings path).
        self._template_zones: list[dict[str, str]] | None = None
        self._template_zones_saturday: list[dict[str, str]] | None = None
        self._template_zones_sunday: list[dict[str, str]] | None = None
        # The form (settings or scheduled change) that opened the day-type
        # step, which of the two it was, and what that step collected.
        self._pending_form: dict[str, Any] = {}
        self._rules_return = "settings"
        self._rules_prefill: dict[str, Any] | None = None
        # Log export: choices, the running download (progress step), and its
        # outcome — a result for the final step or an error key for the form.
        self._log_input: dict[str, Any] = {}
        self._log_from: datetime | None = None
        self._log_to: datetime | None = None
        self._log_task: asyncio.Task[dict[str, Any]] | None = None
        self._log_result: dict[str, Any] | None = None
        self._log_error: str | None = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Top-level menu: change settings, apply a template, or export data."""
        # Returning to the menu discards a template picked earlier, so the
        # plain "settings" entry always shows the stored zones. Without this a
        # back-navigation would leave the template overlaying the form.
        self._template_zones = None
        self._template_zones_saturday = None
        self._template_zones_sunday = None
        self._rules_prefill = None
        # The tariff-template submenu is reached from HERE and from the setup
        # flow, and does opposite things in the two places: here it rewrites
        # this entry's zones, there it creates a new entry. Nothing in the
        # menu labels said so, and the repo owner walked into it while trying
        # to add a second evaluation. Naming the device this menu acts on —
        # and the way to a second one — is the cheapest fix that removes both
        # ambiguities at once.
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "settings",
                "tariff_template",
                "schedule_zones",
                "export",
                "log_export",
            ],
            description_placeholders={"device": self._device_label()},
        )

    def _device_label(self) -> str:
        """How to call this entry's device in the menu text."""
        name = (self.config_entry.data.get(CONF_DEVICE_NAME) or "").strip()
        return name or self.config_entry.title

    # ------------------------------------------------------------------
    # Scheduled tariff-zone change (see zone_schedule.py)
    # ------------------------------------------------------------------

    async def async_step_schedule_zones(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Enter a future zone layout ahead of the date it takes effect.

        Tariff times change on a date known well in advance: grid operators
        publish their module-3 windows for the next year in autumn, and a
        change of supplier or tariff usually falls mid-year. Editing the
        zones on the effective date itself would be too late either way: the
        nightly run that morning still fetches the previous day, which has to
        be split by the old windows. Scheduling keeps both layouts, so each
        day is split by the one that was valid on it.
        """
        errors: dict[str, str] = {}
        entry_data = self.config_entry.data
        today = dt_util.now().date()
        pending = zone_schedule.pending_change(
            entry_data.get(CONF_ZONE_SCHEDULE), today
        )
        active_zones = entry_data.get(CONF_TARIFF_ZONES, DEFAULT_TARIFF_ZONES)

        if user_input is not None:
            if user_input.get(CONF_SCHEDULE_DISCARD):
                new_data = {**entry_data}
                remaining = zone_schedule.without_pending(
                    entry_data.get(CONF_ZONE_SCHEDULE), today
                )
                if remaining:
                    new_data[CONF_ZONE_SCHEDULE] = remaining
                else:
                    new_data.pop(CONF_ZONE_SCHEDULE, None)
                return await self._apply_schedule(new_data)

            raw = dict(user_input)
            rules_done = bool(user_input.pop(_DAY_RULES_DONE, False))
            ticked = bool(user_input.pop(CONF_WEEKEND_OVERRIDE, False))
            zones: list[dict[str, str]] = []
            try:
                zones = _parse_tariff_zones(
                    user_input.get(CONF_TARIFF_ZONES, [])
                )
            except ZoneDefinitionError as err:
                errors[CONF_TARIFF_ZONES] = err.error_key

            valid_from = _parse_schedule_date(
                user_input.get(CONF_SCHEDULE_VALID_FROM)
            )
            if valid_from is None:
                errors[CONF_SCHEDULE_VALID_FROM] = "schedule_date_invalid"
            elif valid_from <= today:
                # Applying "from today" through the schedule would silently
                # re-split days that are already recorded. That is what the
                # plain settings step is for, where the consequences are
                # visible and deliberate.
                errors[CONF_SCHEDULE_VALID_FROM] = "schedule_date_not_future"

            if not errors and ticked and not rules_done:
                self._pending_form = raw
                self._rules_return = "schedule"
                self._rules_prefill = None
                return await self.async_step_day_rules()

            if not errors:
                rules = (
                    self._rules_prefill or _no_day_rules()
                    if ticked
                    else _no_day_rules()
                )
                return await self._apply_schedule(
                    {
                        **entry_data,
                        CONF_ZONE_SCHEDULE: zone_schedule.with_change(
                            entry_data.get(CONF_ZONE_SCHEDULE),
                            active_zones,
                            valid_from,
                            zones,
                            current_rules=_rules_for_schedule(entry_data),
                            rules=_rules_for_schedule(rules),
                        ),
                    }
                )

        # A pending change is shown for editing; otherwise the form starts
        # from the active zones on the next 1 January — the most common date,
        # but freely editable for a mid-year tariff change. Prefilling the
        # zones matters either way: retyping five switch points invites typos.
        if user_input is not None:
            defaults = raw
        elif pending is not None:
            # A pending entry without rule keys inherits today's rules, so ask
            # the schedule what is really valid on its date.
            pending_rules = _rules_from_schedule(
                _pending_layout(entry_data, pending)
            )
            defaults = {
                CONF_SCHEDULE_VALID_FROM: pending[zone_schedule.VALID_FROM],
                CONF_TARIFF_ZONES: pending[zone_schedule.ZONES],
                CONF_WEEKEND_OVERRIDE: _has_day_rules(pending_rules),
            }
        else:
            defaults = {
                CONF_SCHEDULE_VALID_FROM: date(today.year + 1, 1, 1).isoformat(),
                CONF_TARIFF_ZONES: active_zones,
                CONF_WEEKEND_OVERRIDE: _has_day_rules(entry_data),
            }

        schema: dict[Any, Any] = {
            vol.Required(
                CONF_SCHEDULE_VALID_FROM,
                default=defaults.get(CONF_SCHEDULE_VALID_FROM, ""),
            ): DateSelector(),
            vol.Required(
                CONF_TARIFF_ZONES,
                default=_format_tariff_zones(
                    defaults.get(CONF_TARIFF_ZONES, active_zones)
                ),
            ): TextSelector(TextSelectorConfig(multiple=True)),
        }
        schema[
            vol.Optional(
                CONF_WEEKEND_OVERRIDE,
                default=defaults.get(
                    CONF_WEEKEND_OVERRIDE, _has_day_rules(entry_data)
                ),
            )
        ] = BooleanSelector()
        if pending is not None:
            schema[
                vol.Optional(CONF_SCHEDULE_DISCARD, default=False)
            ] = BooleanSelector()

        return self.async_show_form(
            step_id="schedule_zones",
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders={
                "active": ", ".join(_format_tariff_zones(active_zones)),
                "pending": (
                    pending[zone_schedule.VALID_FROM]
                    if pending is not None
                    else "-"
                ),
            },
        )

    async def async_step_day_rules(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Different times for Saturday, Sunday and public holidays.

        Reached from the settings form or the scheduled-change form when
        their checkbox is ticked; hands the finished form back to whichever
        opened it.
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            rules, errors = _read_day_rules(user_input)
            if not errors:
                self._rules_prefill = rules
                form = {
                    **self._pending_form,
                    **rules,
                    CONF_WEEKEND_OVERRIDE: True,
                    _DAY_RULES_DONE: True,
                }
                if self._rules_return == "schedule":
                    self._pending_form = form
                    return await self.async_step_schedule_zones(form)
                return await self.async_step_settings(form)
        prefill = user_input
        if prefill is None:
            if self._rules_prefill is not None:
                prefill = self._rules_prefill
            elif self._rules_return == "schedule":
                pending = zone_schedule.pending_change(
                    self.config_entry.data.get(CONF_ZONE_SCHEDULE),
                    dt_util.now().date(),
                )
                prefill = (
                    _rules_from_schedule(
                        _pending_layout(self.config_entry.data, pending)
                    )
                    if pending is not None
                    else self.config_entry.data
                )
            else:
                prefill = {
                    CONF_TARIFF_ZONES_SATURDAY: self._template_zones_saturday
                    if self._template_zones_saturday is not None
                    else self.config_entry.data.get(CONF_TARIFF_ZONES_SATURDAY),
                    CONF_TARIFF_ZONES_SUNDAY: self._template_zones_sunday
                    if self._template_zones_sunday is not None
                    else self.config_entry.data.get(CONF_TARIFF_ZONES_SUNDAY),
                    CONF_HOLIDAYS: day_rules.holiday_mode(self.config_entry.data),
                }
        return self.async_show_form(
            step_id="day_rules",
            data_schema=_day_rules_schema(prefill),
            errors=errors,
        )

    async def _apply_schedule(
        self, new_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """Persist a schedule change and reload the entry.

        No SMGW round trip: the schedule is local bookkeeping. The reload lets
        the coordinator re-arm its midnight timer — and promote the change
        right away if the user dated it for today via some other path.
        """
        self.hass.config_entries.async_update_entry(
            self.config_entry, data=new_data
        )
        await self.hass.config_entries.async_reload(
            self.config_entry.entry_id
        )
        return self.async_create_entry(title="", data={})

    async def async_step_tariff_template(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer the tariff templates as buttons."""
        return self.async_show_menu(
            step_id="tariff_template",
            menu_options=[
                "tariff_go",
                "tariff_heat",
                "tariff_flat",
                "tariff_weekend",
                "tariff_custom",
            ],
        )

    async def async_step_tariff_go(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Prefill the settings form with the Octopus Go windows."""
        self._template_zones = TARIFF_TEMPLATES[TARIFF_TEMPLATE_GO]
        self._template_zones_saturday = []
        self._template_zones_sunday = []
        return await self.async_step_settings()

    async def async_step_tariff_weekend(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Prefill the settings form with HT/NT windows, weekend differing."""
        tpl = TARIFF_TEMPLATES_DAY_TYPES[TARIFF_TEMPLATE_WEEKEND]
        self._template_zones = tpl[CONF_TARIFF_ZONES]
        self._template_zones_saturday = tpl[CONF_TARIFF_ZONES_SATURDAY]
        self._template_zones_sunday = tpl[CONF_TARIFF_ZONES_SUNDAY]
        return await self.async_step_settings()

    async def async_step_tariff_heat(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Prefill the settings form with the Octopus Heat windows."""
        self._template_zones = TARIFF_TEMPLATES[TARIFF_TEMPLATE_HEAT]
        self._template_zones_saturday = []
        self._template_zones_sunday = []
        return await self.async_step_settings()

    async def async_step_tariff_flat(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Prefill the settings form with the single zone of a one-price tariff."""
        self._template_zones = TARIFF_TEMPLATES[TARIFF_TEMPLATE_FLAT]
        self._template_zones_saturday = []
        self._template_zones_sunday = []
        return await self.async_step_settings()

    async def async_step_tariff_custom(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Prefill the settings form with the neutral two-zone default."""
        self._template_zones = TARIFF_TEMPLATES[TARIFF_TEMPLATE_CUSTOM]
        self._template_zones_saturday = []
        self._template_zones_sunday = []
        return await self.async_step_settings()

    # ------------------------------------------------------------------
    # Data export (period preset -> prefilled, editable date range)
    # ------------------------------------------------------------------

    async def async_step_export(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 1: pick a period preset and the file outputs."""
        errors: dict[str, str] = {}

        if user_input is not None:
            if not (
                user_input[ATTR_DOWNLOAD_CMS]
                or user_input[ATTR_WRITE_CSV]
                or user_input[ATTR_WRITE_XLSX]
            ):
                errors["base"] = "no_outputs"
            else:
                self._export_input = user_input
                self._export_from, self._export_to = _period_range(
                    user_input[ATTR_PERIOD]
                )
                return await self.async_step_export_dates()

        d = user_input or {}
        schema = vol.Schema(
            {
                vol.Required(
                    ATTR_PERIOD, default=d.get(ATTR_PERIOD, "last_month")
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=list(PERIOD_PRESETS),
                        mode=SelectSelectorMode.DROPDOWN,
                        translation_key="export_period",
                    )
                ),
                vol.Required(
                    ATTR_DOWNLOAD_CMS, default=d.get(ATTR_DOWNLOAD_CMS, True)
                ): BooleanSelector(),
                vol.Required(
                    ATTR_WRITE_CSV, default=d.get(ATTR_WRITE_CSV, True)
                ): BooleanSelector(),
                vol.Required(
                    ATTR_WRITE_XLSX, default=d.get(ATTR_WRITE_XLSX, True)
                ): BooleanSelector(),
            }
        )
        return self.async_show_form(
            step_id="export", data_schema=schema, errors=errors
        )

    async def async_step_export_dates(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2: confirm/edit the prefilled date range, then start the export.

        Also the landing step when the export failed: the progress step hands
        back here with the error, so the user can adjust and retry.
        """
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        if self._export_error:
            errors["base"] = self._export_error
            placeholders = self._export_error_placeholders
            self._export_error = None
            self._export_error_placeholders = {}
            # A download that fails before its first await finishes inside the
            # submit call, and the flow manager then replays that same input
            # into this step. Taking it as a new submission would restart the
            # failing export in a loop, so show the form with the error.
            user_input = None

        if user_input is not None:
            from_dt = self._coerce_dt(user_input.get(ATTR_FROM_DATETIME))
            to_dt = self._coerce_dt(user_input.get(ATTR_TO_DATETIME))
            if from_dt is None or to_dt is None:
                errors["base"] = "invalid_range"
            else:
                try:
                    # Same validation as the service path (from<to, future day,
                    # 760-day limit). Each carries a translation_key that
                    # doubles as the options.error key.
                    _validate_range(from_dt, to_dt)
                except ServiceValidationError as err:
                    errors["base"] = err.translation_key or "export_failed"
                else:
                    self._export_from, self._export_to = from_dt, to_dt
                    return await self.async_step_export_run()

        # Prefill with the submitted values (on error) or the chosen range.
        submitted = user_input or {}
        suggested = {
            ATTR_FROM_DATETIME: submitted.get(ATTR_FROM_DATETIME)
            or self._fmt(self._export_from),
            ATTR_TO_DATETIME: submitted.get(ATTR_TO_DATETIME)
            or self._fmt(self._export_to),
        }
        schema = self.add_suggested_values_to_schema(
            vol.Schema(
                {
                    vol.Required(ATTR_FROM_DATETIME): DateTimeSelector(),
                    vol.Required(ATTR_TO_DATETIME): DateTimeSelector(),
                }
            ),
            suggested,
        )
        return self.async_show_form(
            step_id="export_dates",
            data_schema=schema,
            errors=errors,
            # The error texts of a split export name the failed part; the
            # frontend fills an error's placeholders from these.
            description_placeholders=placeholders,
        )

    async def async_step_export_run(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show progress while the meter values download.

        A range over three months takes several gateway requests with pauses
        in between, so the export runs as a task behind HA's progress screen
        instead of blocking the form. The ring shows the finished parts; while
        a part downloads, it creeps forward on an estimate.
        """
        if self._export_task is None:
            self._export_task = self.hass.async_create_task(
                run_export(
                    self.hass,
                    self.config_entry.runtime_data,
                    self._export_from,
                    self._export_to,
                    download_cms=self._export_input[ATTR_DOWNLOAD_CMS],
                    do_csv=self._export_input[ATTR_WRITE_CSV],
                    do_xlsx=self._export_input[ATTR_WRITE_XLSX],
                    progress=self.async_update_progress,
                )
            )
        if not self._export_task.done():
            return self.async_show_progress(
                step_id="export_run",
                progress_action="export",
                progress_task=self._export_task,
            )

        task, self._export_task = self._export_task, None
        try:
            self._export_result = task.result()
        except ServiceValidationError as err:
            self._export_error = err.translation_key or "export_failed"
        except HomeAssistantError as err:
            if err.translation_key in _EXPORT_FORM_ERRORS:
                self._export_error = err.translation_key
                self._export_error_placeholders = dict(
                    err.translation_placeholders or {}
                )
            else:
                self._export_error = "export_failed"
        except Exception:  # noqa: BLE001 - surface as a form error
            _LOGGER.exception("Export via options flow failed")
            self._export_error = "export_failed"
        if self._export_error:
            return self.async_show_progress_done(next_step_id="export_dates")
        return self.async_show_progress_done(next_step_id="export_finish")

    async def async_step_export_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the download links and keep a copy as a notification."""
        result = self._export_result or {}
        links = build_links_markdown(result.get("files", {})) or "_(keine Dateien)_"
        self._notify_export(result, links)
        split = result.get("parts", 1) > 1
        late = bool(result.get("parts_without_data"))
        reason = "export_done" + ("_split" if split else "") + (
            "_late" if late else ""
        )
        return self.async_abort(
            reason=reason,
            description_placeholders={
                "links": links,
                "expires": valid_until_label(result.get("files_valid_until"))
                or "–",
                "parts": str(result.get("parts", 1)),
                "data_from": data_from_label(self.hass, result),
            },
        )

    @staticmethod
    def _fmt(value: datetime | None) -> str:
        return value.strftime("%Y-%m-%d %H:%M:%S") if value else ""

    @staticmethod
    def _coerce_dt(value: Any) -> datetime | None:
        """Parse a datetime selector value (str or datetime) to local naive."""
        if value is None:
            return None
        dt = value if isinstance(value, datetime) else dt_util.parse_datetime(value)
        if dt is None:
            return None
        if dt.tzinfo is not None:
            dt = dt_util.as_local(dt).replace(tzinfo=None)
        return dt

    def _notify_export(self, result: dict[str, Any], links: str) -> None:
        """Post a persistent notification as a lasting copy of the links."""
        message = (
            f"{export_summary(self.hass, result)}\n\n{links}"
            f"{validity_note(result.get('files_valid_until'))}"
        )
        persistent_notification.async_create(
            self.hass,
            message,
            title="SMGW Export",
            notification_id=f"smgw_export_{self.config_entry.entry_id}",
        )

    # ------------------------------------------------------------------
    # Log export (period -> dates -> progress while fetching -> links)
    # ------------------------------------------------------------------

    async def async_step_log_export(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 1: pick a period preset and the file outputs."""
        errors: dict[str, str] = {}

        if user_input is not None:
            if not (
                user_input[ATTR_DOWNLOAD_CMS]
                or user_input[ATTR_WRITE_CSV]
                or user_input[ATTR_WRITE_XLSX]
            ):
                errors["base"] = "no_outputs"
            else:
                self._log_input = user_input
                self._log_from, self._log_to = log_period_range(
                    user_input[ATTR_PERIOD]
                )
                return await self.async_step_log_export_dates()

        d = user_input or {}
        schema = vol.Schema(
            {
                vol.Required(
                    ATTR_PERIOD, default=d.get(ATTR_PERIOD, "last_month")
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=list(LOG_PERIOD_PRESETS),
                        mode=SelectSelectorMode.DROPDOWN,
                        translation_key="log_period",
                    )
                ),
                vol.Required(
                    ATTR_DOWNLOAD_CMS, default=d.get(ATTR_DOWNLOAD_CMS, True)
                ): BooleanSelector(),
                vol.Required(
                    ATTR_WRITE_CSV, default=d.get(ATTR_WRITE_CSV, True)
                ): BooleanSelector(),
                vol.Required(
                    ATTR_WRITE_XLSX, default=d.get(ATTR_WRITE_XLSX, True)
                ): BooleanSelector(),
            }
        )
        return self.async_show_form(
            step_id="log_export", data_schema=schema, errors=errors
        )

    async def async_step_log_export_dates(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2: confirm/edit the prefilled range, then start the download.

        Also the landing step when the download failed: the progress step
        hands back here with the error, so the user can adjust and retry.
        """
        errors: dict[str, str] = {}
        if self._log_error:
            errors["base"] = self._log_error
            self._log_error = None
            # A download that fails before its first await finishes inside the
            # submit call, and the flow manager then replays that same input
            # into this step. Taking it as a new submission would restart the
            # failing download in a loop, so show the form with the error.
            user_input = None

        if user_input is not None:
            from_dt = self._coerce_dt(user_input.get(ATTR_FROM_DATETIME))
            to_dt = self._coerce_dt(user_input.get(ATTR_TO_DATETIME))
            if from_dt is None or to_dt is None:
                errors["base"] = "invalid_range"
            elif from_dt >= to_dt:
                errors["base"] = "from_after_to"
            elif to_dt.date() > dt_util.now().date():
                # Only a future DAY is refused (catches typos like 2062). A
                # later time TODAY is accepted on purpose. An external review
                # (2026-10-02) suggested refusing it too; tested on a real
                # gateway the same day, an end later today simply returns
                # everything up to now - the only difference is that the
                # export's own login entry falls into the range. Refusing it
                # would restrict without protecting anything, so not done.
                errors["base"] = "to_in_future"
            else:
                # No age limit here, unlike the meter export: the gateway
                # keeps a number of entries, not a number of days, and
                # "everything" is exactly what this export is for.
                self._log_from, self._log_to = from_dt, to_dt
                return await self.async_step_log_export_run()

        suggested = {
            ATTR_FROM_DATETIME: (user_input or {}).get(ATTR_FROM_DATETIME)
            or self._fmt(self._log_from),
            ATTR_TO_DATETIME: (user_input or {}).get(ATTR_TO_DATETIME)
            or self._fmt(self._log_to),
        }
        schema = self.add_suggested_values_to_schema(
            vol.Schema(
                {
                    vol.Required(ATTR_FROM_DATETIME): DateTimeSelector(),
                    vol.Required(ATTR_TO_DATETIME): DateTimeSelector(),
                }
            ),
            suggested,
        )
        return self.async_show_form(
            step_id="log_export_dates", data_schema=schema, errors=errors
        )

    async def async_step_log_export_run(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show progress while the log downloads.

        A long range may take many gateway requests, so the download runs as
        a task behind HA's progress screen instead of blocking the form.
        """
        if self._log_task is None:
            self._log_task = self.hass.async_create_task(
                run_log_export(
                    self.hass,
                    self.config_entry.runtime_data,
                    self._log_from,
                    self._log_to,
                    download_cms=self._log_input[ATTR_DOWNLOAD_CMS],
                    do_csv=self._log_input[ATTR_WRITE_CSV],
                    do_xlsx=self._log_input[ATTR_WRITE_XLSX],
                )
            )
        if not self._log_task.done():
            return self.async_show_progress(
                step_id="log_export_run",
                progress_action="log_export",
                progress_task=self._log_task,
            )

        task, self._log_task = self._log_task, None
        try:
            self._log_result = task.result()
        except ServiceValidationError as err:
            self._log_error = err.translation_key or "log_export_failed"
        except Exception:  # noqa: BLE001 - surface as a form error
            _LOGGER.exception("Log export via options flow failed")
            self._log_error = "log_export_failed"
        if self._log_error:
            return self.async_show_progress_done(next_step_id="log_export_dates")
        return self.async_show_progress_done(next_step_id="log_export_finish")

    async def async_step_log_export_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the download links and keep a copy as a notification."""
        result = self._log_result or {}
        links = build_links_markdown(result.get("files", {})) or "_(keine Dateien)_"
        parts = result.get("parts", 1)

        message = f"{result.get('entry_count', 0)} Logeinträge"
        if parts > 1:
            message += (
                f", in {parts} Teilabrufen geholt (das SMGW gibt höchstens "
                "1000 Einträge pro Abruf heraus)"
            )
        message += "."
        if not result.get("complete", True):
            message += (
                " Achtung: Die Vollständigkeitsprüfung hat Auffälligkeiten "
                "gefunden, Details im Blatt „Info“ der Excel-Datei."
            )
        valid_until = result.get("files_valid_until")
        persistent_notification.async_create(
            self.hass,
            f"{message}\n\n{links}{validity_note(valid_until)}",
            title="SMGW Logdaten",
            notification_id=f"smgw_log_export_{self.config_entry.entry_id}",
        )

        if not result.get("complete", True):
            reason = "log_export_incomplete"
        elif parts > 1:
            reason = "log_export_done_split"
        else:
            reason = "log_export_done"
        return self.async_abort(
            reason=reason,
            description_placeholders={
                "links": links,
                "expires": valid_until_label(valid_until) or "–",
                "count": str(result.get("entry_count", 0)),
                "parts": str(parts),
            },
        )

    # ------------------------------------------------------------------
    # Connection / tariff settings (the former single options step)
    # ------------------------------------------------------------------

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the connection and tariff settings."""
        errors: dict[str, str] = {}

        if user_input is not None:
            raw = dict(user_input)
            rules_done = bool(user_input.pop(_DAY_RULES_DONE, False))
            ticked = bool(user_input.pop(CONF_WEEKEND_OVERRIDE, False))
            # Validate the tariff-zone definition first (pure local check) so
            # a malformed entry never triggers a needless SMGW round trip.
            try:
                user_input[CONF_TARIFF_ZONES] = _parse_tariff_zones(
                    user_input.get(CONF_TARIFF_ZONES, [])
                )
            except ZoneDefinitionError as err:
                errors[CONF_TARIFF_ZONES] = err.error_key

            if errors:
                return self.async_show_form(
                    step_id="settings",
                    data_schema=_build_schema(
                        {**self.config_entry.data, **raw}
                    ),
                    errors=errors,
                )

            if ticked and not rules_done:
                self._pending_form = raw
                self._rules_return = "settings"
                return await self.async_step_day_rules()
            if not ticked:
                user_input.update(_no_day_rules())

            new_data = {**self.config_entry.data, **user_input}

            # With a schedule the entry's zone keys are only the projection of
            # "valid today", rewritten from the schedule at every load. A plain
            # edit would be undone by the next reload, so record it in the
            # schedule as a change that takes effect today.
            if new_data.get(CONF_ZONE_SCHEDULE):
                old_layout = day_rules.entry_layout(self.config_entry.data)
                if day_rules.entry_layout(new_data) != old_layout:
                    new_data[CONF_ZONE_SCHEDULE] = zone_schedule.with_change(
                        new_data[CONF_ZONE_SCHEDULE],
                        old_layout[zone_schedule.ZONES],
                        dt_util.now().date(),
                        new_data[CONF_TARIFF_ZONES],
                        current_rules=_rules_for_schedule(
                            self.config_entry.data
                        ),
                        rules=_rules_for_schedule(new_data),
                    )

            # Normalize empty device name to absent so sensor falls back to default.
            if not new_data.get(CONF_DEVICE_NAME, "").strip():
                new_data.pop(CONF_DEVICE_NAME, None)

            client = SmgwClient(
                base_url=new_data[CONF_URL],
                username=new_data[CONF_USERNAME],
                password=new_data[CONF_PASSWORD],
                lock=gateway_lock(
                    self.hass, new_data[CONF_URL], new_data[CONF_USERNAME]
                ),
            )

            old_meter_id = self.config_entry.data.get(CONF_METER_ID)
            # Additional evaluations of the same meter that follow this entry
            # to the new meter id on a hardware swap.
            swap_companions: list[ConfigEntry] = []

            try:
                # Always inspect the *full* dropdown so we can decide whether
                # the configured meter is still present, was swapped, or
                # vanished from a multi-meter SMGW. Passing no target makes
                # device_info.meter_id default to the first dropdown option,
                # but we *only* adopt that as the entry's meter id in the
                # narrow "single-meter SMGW + hardware swap" case below.
                device_info = await client.async_validate_and_get_device_info()
                available = device_info.available_meter_ids

                if old_meter_id and old_meter_id in available:
                    # Configured meter still present — keep it. This is the
                    # common case and prevents silent corruption of entries
                    # that point to a non-first meter on a multi-meter SMGW.
                    new_data[CONF_METER_ID] = old_meter_id
                elif old_meter_id and len(available) == 1:
                    # Old id gone and only one meter is currently visible —
                    # *might* be a single-meter hardware swap, but only if
                    # the user is not running this SMGW in a multi-meter
                    # setup. Otherwise the "one option left" could just mean
                    # the second meter is temporarily missing from the
                    # SMGW's dropdown (PLC glitch, firmware update, ...),
                    # and adopting it would silently re-point this entry at
                    # the wrong meter.
                    #
                    # Additional evaluations of the same meter with the same
                    # login are no second meter: they read the swapped meter
                    # too and move to the new id together with this entry.
                    companions = [
                        e
                        for e in _entries_for_meter_login(
                            self.hass,
                            old_meter_id,
                            self.config_entry.data.get(CONF_USERNAME, ""),
                        )
                        if e.entry_id != self.config_entry.entry_id
                    ]
                    companion_ids = {e.entry_id for e in companions}
                    other_entries = [
                        e
                        for e in self.hass.config_entries.async_entries(DOMAIN)
                        if e.entry_id != self.config_entry.entry_id
                        and e.entry_id not in companion_ids
                    ]
                    same_smgw_other_entry_exists = any(
                        e.data.get(CONF_URL) == new_data[CONF_URL]
                        and e.data.get(CONF_USERNAME) == new_data[CONF_USERNAME]
                        for e in other_entries
                    )
                    remaining_used_by_other = any(
                        e.data.get(CONF_METER_ID) == device_info.meter_id
                        for e in other_entries
                    )
                    if (
                        same_smgw_other_entry_exists
                        or remaining_used_by_other
                    ):
                        # Multi-meter context is detected (either by a
                        # sibling entry on the same SMGW or by the remaining
                        # id already being claimed by another entry). Refuse
                        # the auto-swap and surface as error.
                        _LOGGER.error(
                            "Configured meter %s missing from SMGW dropdown. "
                            "Only %s remains, but this looks like a "
                            "multi-meter setup (sibling entries detected). "
                            "Refusing to silently re-point this entry. "
                            "Remove and re-add it instead.",
                            old_meter_id, device_info.meter_id,
                        )
                        errors["base"] = "configured_meter_missing"
                    else:
                        # Genuine single-meter SMGW: classic hardware swap.
                        _LOGGER.info(
                            "Meter ID changed from %s to %s - hardware "
                            "replacement detected on single-meter SMGW. "
                            "Updating stored meter ID of this entry and %d "
                            "additional evaluation(s), entities unchanged.",
                            old_meter_id, device_info.meter_id,
                            len(companions),
                        )
                        new_data[CONF_METER_ID] = device_info.meter_id
                        swap_companions = companions
                elif old_meter_id:
                    # Multi-meter SMGW and configured meter vanished — we
                    # can't pick a replacement blindly. Surface as error so
                    # the user explicitly removes and re-adds the entry.
                    _LOGGER.error(
                        "Configured meter %s no longer in SMGW dropdown. "
                        "Available: %s. Remove this entry and add it again "
                        "to pick a meter.",
                        old_meter_id, available,
                    )
                    errors["base"] = "configured_meter_missing"
                else:
                    # No stored meter id (defensive fallback — should not
                    # occur on existing entries since CONF_METER_ID has been
                    # written during setup since v1.x).
                    new_data[CONF_METER_ID] = device_info.meter_id
            except SmgwAuthError:
                errors["base"] = "invalid_auth"
            except SmgwConnectionError:
                errors["base"] = "cannot_connect"
            except SmgwParseError as err:
                _LOGGER.error("SMGW validation failed: %s", err)
                errors["base"] = "parse_error"
            except Exception:
                _LOGGER.exception("Unexpected error during connection test")
                errors["base"] = "unknown"
            finally:
                await client.close()

            if not errors:
                # Re-sync the config-entry unique id when meter id (hardware
                # swap) or username changed, so the duplicate guard keeps
                # matching reality. Entities/devices ride on instance_id, not
                # this unique_id, so history is unaffected (see test
                # test_meter_swap_keeps_identity). Additional evaluations of
                # a swapped meter get the new meter id the same way. Refuse
                # if any new identity would collide with another configured
                # entry.
                updates = [(self.config_entry, new_data)] + [
                    (e, {**e.data, CONF_METER_ID: new_data[CONF_METER_ID]})
                    for e in swap_companions
                ]
                if any(
                    _expected_unique_id(data) != entry.unique_id
                    and _unique_id_collision(
                        self.hass, _expected_unique_id(data), entry.entry_id
                    )
                    for entry, data in updates
                ):
                    errors["base"] = "duplicate_login"
                else:
                    for entry, data in updates:
                        if data.get(CONF_METER_ID) != entry.data.get(
                            CONF_METER_ID
                        ):
                            # The new meter is taken over, so the notice
                            # about the vanished one is settled.
                            ir.async_delete_issue(
                                self.hass, DOMAIN, meter_issue_id(entry.entry_id)
                            )
                        self.hass.config_entries.async_update_entry(
                            entry,
                            data=data,
                            unique_id=_expected_unique_id(data),
                        )
                    for entry, _data in updates:
                        await self.hass.config_entries.async_reload(
                            entry.entry_id
                        )
                    return self.async_create_entry(title="", data={})

        # A template chosen from the menu overrides the stored zones for
        # display only — the user still reviews and submits the form.
        template = (
            {
                CONF_TARIFF_ZONES: self._template_zones,
                CONF_TARIFF_ZONES_SATURDAY: self._template_zones_saturday or [],
                CONF_TARIFF_ZONES_SUNDAY: self._template_zones_sunday or [],
            }
            if self._template_zones is not None and user_input is None
            else {}
        )
        return self.async_show_form(
            step_id="settings",
            # On a re-shown form (error) keep what the user typed; a fresh
            # form is prefilled from the stored entry data, or from the
            # template the user just picked.
            data_schema=_build_schema(
                {**self.config_entry.data, **template, **(user_input or {})}
                | (
                    {CONF_WEEKEND_OVERRIDE: _has_day_rules(template)}
                    if template
                    else {}
                )
            ),
            errors=errors,
        )
