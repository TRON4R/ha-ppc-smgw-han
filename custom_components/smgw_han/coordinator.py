"""Data coordinator for SMGW HAN integration."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from functools import partial, reduce
from datetime import date, datetime, time, timedelta
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import translation
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_time,
    async_track_time_change,
)
from homeassistant.helpers.storage import Store
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util

from . import day_rules, zone_schedule
from .const import (
    CLOSING_WAIT_MINUTES,
    CONF_DEVICE_NAME,
    CONF_INSTANCE_ID,
    CONF_METER_ID,
    CONF_UPDATE_TIME,
    CONF_ZONE_SCHEDULE,
    DATA_INTERPOLATED,
    DEFAULT_DEVICE_NAME,
    DEFAULT_UPDATE_TIME,
    DOMAIN,
    EXC_SETUP_FETCH_FAILED,
    HOLIDAYS_OFF,
    ISSUE_FETCH_FAILED,
    ISSUE_FETCH_RETRYING,
    ISSUE_METER_MISSING,
    ISSUE_METER_MISSING_SEVERAL,
    ISSUE_NO_RECENT_DATA,
    NOTIFY_DATA_GAP,
    NOTIFY_READING_GAP,
    OBIS_EXPORT,
    OBIS_IMPORT,
    RETRY_DELAYS_MINUTES,
    SENSOR_DAILY_CONSUMPTION_TOTAL,
    SENSOR_DAILY_FEEDIN_TOTAL,
    SENSOR_DATE,
    SENSOR_METER_CONSUMPTION_PREV_DAY_CLOSE,
    SENSOR_METER_FEEDIN_PREV_DAY_CLOSE,
    STALE_DAYS_THRESHOLD,
    STORE_VERSION,
    TEXT_GAP_INCOMPLETE,
    TEXT_GAP_INTERPOLATED,
    ZONE_NAME,
    ZONE_TIME,
    device_slug,
    slot_key,
    switch_key,
)
from .downloads import async_remove_expired_exports
from .gateway_id import normalize_gateway_id
from .smgw_client import (
    CMS_EXPORT_READ_TIMEOUT_S,
    DailyData,
    LogExportResult,
    MissingReading,
    SmgwAuthError,
    SmgwClient,
    SmgwClientError,
    SmgwDayNotClosedError,
    SmgwLogLimitError,
    SmgwMeterMissingError,
    SmgwNoDataError,
    SmgwServerError,
    SmgwTimeoutError,
    TariffZones,
    measured_readings,
)

_LOGGER = logging.getLogger(__name__)

# coordinator.data keys whose meaning depends on the configured tariff zones.
# They must never be published under a zone definition they were not computed
# with (the values would look plausible but be mislabeled).
_ZONE_DEPENDENT_KEY_PREFIXES = (
    "daily_consumption_slot_",
    "meter_consumption_switch_",
)

# Store key for the registers (OBIS codes) the configured meter has delivered,
# with that meter's number: {"meter": "1lgz...", "obis": [...]}. It lives in
# the store only and never in coordinator.data, which the diagnostics file
# shows in full - the meter number must not appear there unmasked.
_REGISTERS_KEY = "_registers"


def no_data_issue_id(entry_id: str) -> str:
    """Repair issue id for the 'no recent data' issue of a config entry.

    Single source of truth shared by the coordinator (create/delete on
    fetch) and ``async_remove_entry`` (cleanup when the entry is removed).
    """
    return f"{ISSUE_NO_RECENT_DATA}_{entry_id}"


def fetch_issue_id(entry_id: str) -> str:
    """Repair issue id for the "nightly fetch failed" issue of an entry.

    One id for both the "still retrying" and the "gave up" state: the
    entry updates in place as the situation develops instead of stacking
    two notices for a single outage.
    """
    return f"{ISSUE_FETCH_FAILED}_{entry_id}"


def meter_issue_id(entry_id: str) -> str:
    """Repair issue id for "configured meter not in the gateway's list"."""
    return f"{ISSUE_METER_MISSING}_{entry_id}"


def data_gap_notification_id(entry_id: str) -> str:
    """Persistent-notification id for an entry's staleness warning."""
    return f"{DOMAIN}_{NOTIFY_DATA_GAP}_{entry_id}"


def reading_gap_notification_id(entry_id: str, day: date) -> str:
    """Persistent-notification id for missing readings on one day.

    One id per day: a missing midnight reading concerns two days, and the
    second notice must not replace the first.
    """
    return f"{DOMAIN}_{NOTIFY_READING_GAP}_{entry_id}_{day.isoformat()}"


class FetchFailed(UpdateFailed):
    """A failed daily fetch, explained for the notices.

    ``reason`` is the user-facing explanation in the reader's language,
    ``detail`` the technical English text that goes below it. The message
    itself stays English, for the log.
    """

    def __init__(self, message: str, *, reason: str, detail: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.detail = detail


def _reason_and_detail(err: Exception) -> tuple[str, str]:
    """What a fetch notice says about ``err``: explanation and details."""
    if isinstance(err, FetchFailed):
        return err.reason, err.detail
    return str(err), "—"


# Used when the translation cache has no strings for this integration yet.
# Mirrors the English source text in strings.json.
_DATA_GAP_FALLBACK_TITLE = "SMGW daily data is missing"
_DATA_GAP_FALLBACK_BODY = (
    "No daily values have been recorded since {last_date}: {days} day(s) "
    "are missing ({first_missing} to {last_missing}). Home Assistant "
    "cannot add them to the sensors retroactively. The readings may "
    "still be stored in the gateway, in which case the export service "
    "can retrieve them. This notice stays until you dismiss it."
)
_READING_GAP_FALLBACK = {
    "reading_gap_interpolated.title": "{device}: {count} interpolated ({date})",
    "reading_gap_interpolated.description": (
        "{intro}\n\n{readings}\n\nCalculated from this: {sensors}.\n\nThis "
        "is accepted practice: the German VDE FNN rules on substitute"
        " values (December 2026) allow interpolation for up to 7 "
        "missing readings in a row.\n\nPossible cause: a self-test "
        "(about every 28 days) or another temporary outage of the "
        "gateway at exactly the moment the reading was due."
    ),
    "reading_gap_incomplete.title": (
        "{device}: readings missing, sensors incomplete ({date})"
    ),
    "reading_gap_incomplete.description": (
        "The **gateway** recorded {what} {gaps}. The **sensors** are "
        "therefore incomplete.\n\nUnknown: {sensors}.\n\n{reason}"
    ),
    "gap_count_one": "1 missing reading",
    "gap_count_many": "{count} missing readings",
    "gap_intro_one": (
        "The **gateway** did not record one reading that is needed. "
        "The **sensors** are complete all the same, because it could "
        "be interpolated:"
    ),
    "gap_intro_many": (
        "The **gateway** did not record {count} readings that are "
        "needed. The **sensors** are complete all the same, because "
        "they could be interpolated:"
    ),
    "gap_reading": (
        "- {time}, {register}: {value} kWh, at most {deviation} kWh "
        "off"
    ),
    "gap_register_import": "consumption (1.8.0)",
    "gap_register_export": "feed-in (2.8.0)",
    "gap_what_all": "no readings",
    "gap_what_register": "no readings for {register}",
    "gap_at": "at {first}",
    "gap_between": "from {first} to {last}",
    "gap_from": "from {first} on",
    "gap_until": "until {last}",
    "gap_all_day": "all day",
    "gap_and": "{first} and {last}",
    "gap_reason_long": (
        "Nothing is interpolated here: the German VDE FNN rules on "
        "substitute values (December 2026) allow that only for up to "
        "7 missing readings in a row. For larger gaps they provide "
        "rough estimates from averages, which the integration does "
        "not make."
    ),
    "gap_reason_repeated_hour": (
        "In the hour that the clock change repeats, a single reading "
        "cannot be assigned to one of the two passes with certainty. "
        "That is why nothing is interpolated there."
    ),
    "gap_also_interpolated": (
        "Also interpolated on this day:\n\n{readings}\n\nCalculated from "
        "this: {sensors}."
    ),
}


class SmgwCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator for daily SMGW HAN data fetching.

    Uses async_track_time_change to trigger exactly at the configured
    time (default 00:15) instead of polling with update_interval.
    """

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        client: SmgwClient,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=None,  # No automatic polling
        )
        self.config_entry = config_entry
        self._client = client
        # Store per entry to avoid collisions
        store_key = f"{DOMAIN}_{config_entry.entry_id}"
        self._store = Store(hass, STORE_VERSION, store_key)
        self._unsub_time_listener: CALLBACK_TYPE | None = None
        # Pending retry after a failed nightly fetch. Must be cancelled on
        # unload — a stray timer on a discarded coordinator is exactly the
        # leak class that bit the 00:15 listener before v3.0.0-beta.3.
        self._unsub_retry: CALLBACK_TYPE | None = None
        self._retry_attempt = 0
        # Registers (OBIS codes) the configured meter has delivered on earlier
        # days. A day without any reading of a known register is a gap, not a
        # meter that lacks it (see SmgwClient._process_readings).
        self._known_registers: set[str] = set()
        # Fires at midnight of a scheduled tariff-zone change (see
        # zone_schedule.py). Cancelled on unload like every other timer.
        self._unsub_zone_switch: CALLBACK_TYPE | None = None

    async def async_setup(self) -> None:
        """Set up the coordinator: load stored data, schedule daily fetch."""
        # A scheduled zone change may have come due while Home Assistant was
        # down or this entry was unloaded. Project the schedule onto today
        # BEFORE anything reads the layout — the store guard below and the
        # sensor platform both build on the active zones.
        self._promote_due_zone_change()
        # Holiday data is loaded off the event loop; every zone lookup below
        # (cache check, startup fetch) then only reads the cache.
        await self.async_preload_holidays()

        refill_sensors = False

        # Load persisted data (NotImplementedError = version mismatch, discard)
        try:
            stored = await self._store.async_load()
        except NotImplementedError:
            _LOGGER.info(
                "Stored data version incompatible with current version %d"
                " - discarding and refetching",
                STORE_VERSION,
            )
            await self._store.async_remove()
            stored = None
        if stored and isinstance(stored, dict):
            self._known_registers = self._registers_from_store(
                stored.pop(_REGISTERS_KEY, None), stored
            )
            # Two different questions, deliberately answered separately:
            #
            #  - Publication safety (here): may the cached per-zone values be
            #    shown? Only if they fit the sensor set that exists RIGHT NOW
            #    AND today's configuration would still split that day the same
            #    way. Otherwise they are plausible-looking but mislabeled.
            #  - Data validity (below): was the cached day computed with the
            #    layout valid ON THAT DAY? That decides whether a refetch
            #    would produce anything better.
            #
            # After a scheduled change they can disagree on purpose: a day
            # cached before it is correctly split by the old layout (no refetch
            # can improve it) yet must not be published under new zone names.
            stored_slots = stored.get("_slot_zone_names")
            if stored_slots is not None:
                sensors_match = stored_slots == self._slot_zone_names
                # The day itself may still be valid, but only a refetch can
                # fill a sensor set that was changed by hand.
                refill_sensors = not sensors_match
            else:
                # Cache written before day types existed: its one layout
                # stands for the sensor set it was published under.
                sensors_match = stored.get("_tariff_zones") == self._zones_config
            if not (sensors_match and self._cached_split_is_current(stored)):
                # Keep only the zone-independent values (total, feed-in, date,
                # closing readings) until a day of the active layout arrives.
                # "_tariff_zones" itself is KEPT: it is the record of what the
                # cache was computed with, and the validity check below needs
                # it to tell a scheduled change (nothing to refetch) from a
                # manual zone edit (refetch now).
                stored = {
                    key: value
                    for key, value in stored.items()
                    if not key.startswith(_ZONE_DEPENDENT_KEY_PREFIXES)
                }
                _LOGGER.info(
                    "Cached day was computed with a different zone layout "
                    "than the one now active - withholding per-zone values"
                )
            self.async_set_updated_data(stored)
            _LOGGER.debug(
                "Loaded stored data for date: %s",
                stored.get(SENSOR_DATE, "unknown"),
            )

        # Check if we need to fetch: either no data at all, or stale data,
        # or tariff time has changed since last fetch
        yesterday = dt_util.now().date() - timedelta(days=1)
        stored_date = self.data.get(SENSOR_DATE) if self.data else None
        needs_fetch = False

        if not self.data:
            _LOGGER.info(
                "No stored data found - attempting initial data fetch"
            )
            needs_fetch = True
        elif stored_date != yesterday.isoformat():
            _LOGGER.info(
                "Stored data is for %s but yesterday is %s - fetching update",
                stored_date,
                yesterday,
            )
            needs_fetch = True
        else:
            # Check if the tariff-zone definition has changed since the last
            # stored data (any change — a switch time or a zone name — alters
            # the computed slots, so it must trigger a refetch).
            stored_zones = self.data.get("_tariff_zones")
            expected_zones = self.zones_config_for(yesterday)
            if stored_zones != expected_zones:
                _LOGGER.info(
                    "Tariff zones changed from %s to %s - refetching data",
                    stored_zones,
                    expected_zones,
                )
                needs_fetch = True
            elif refill_sensors:
                _LOGGER.info(
                    "Zone names changed - refetching %s to fill the sensors",
                    yesterday,
                )
                needs_fetch = True

        if needs_fetch:
            try:
                await self._async_do_daily_fetch(yesterday)
            except UpdateFailed as err:
                if self.data:
                    # Cached values exist, so setup can go ahead. Hand the
                    # failure to the same retry chain the nightly run uses
                    # instead of waiting for the next slot: this branch is
                    # only reached when a day is genuinely missing (see the
                    # needs_fetch conditions above), so there is something
                    # real to recover and the chain stops by itself once
                    # the next scheduled fetch is due. It also raises the
                    # repair issue, which a bare log line never did.
                    _LOGGER.warning(
                        "Startup fetch failed, starting the retry "
                        "chain: %s",
                        err,
                    )
                    self._schedule_retry(err, yesterday)
                else:
                    # No data at all: fail setup so HA retries with its own
                    # backoff instead of leaving empty sensors until the
                    # next nightly fetch. (SmgwNoDataError does NOT land
                    # here — the gateway answered fine and a repair issue
                    # was raised; auth errors propagate to trigger reauth.)
                    # The English message goes to the log, the card shows
                    # the translated reason.
                    reason, _detail = _reason_and_detail(err)
                    raise ConfigEntryNotReady(
                        f"Initial SMGW fetch failed: {err}",
                        translation_domain=DOMAIN,
                        translation_key=EXC_SETUP_FETCH_FAILED,
                        translation_placeholders={"reason": reason},
                    ) from err

        # Register the daily time listener only after everything above
        # succeeded: an aborted setup (ConfigEntryNotReady / auth -> reauth)
        # must not leave an orphaned listener behind that keeps fetching on a
        # discarded coordinator instance across HA's setup retries.
        self._schedule_daily_fetch()
        self._schedule_zone_switch()

        # A persistent notification does not survive a restart, so the
        # staleness check has to run here too - otherwise a gap that was
        # flagged yesterday would silently disappear on the next reboot
        # and only come back at the following nightly fetch.
        await self._async_check_data_gap()

    def _configured_fetch_time(self) -> time:
        """Return the configured daily fetch time, falling back to 00:15."""
        time_str = self.config_entry.data.get(
            CONF_UPDATE_TIME, DEFAULT_UPDATE_TIME
        )
        try:
            return time.fromisoformat(time_str)
        except ValueError:
            _LOGGER.warning(
                "Invalid time format '%s', falling back to 00:15", time_str
            )
            return time(0, 15)

    def _schedule_daily_fetch(self) -> None:
        """Register a time-based trigger for the daily data fetch."""
        if self._unsub_time_listener:
            self._unsub_time_listener()

        fetch_time = self._configured_fetch_time()

        self._unsub_time_listener = async_track_time_change(
            self.hass,
            self._handle_fetch_time,
            # The spring clock change removes 02:00-02:59 and HA then skips the
            # trigger for that day, so the same minute of 03:00 stands in.
            hour=[2, 3] if fetch_time.hour == 2 else fetch_time.hour,
            minute=fetch_time.minute,
            second=0,
        )

        _LOGGER.info(
            "Scheduled daily SMGW data fetch at %02d:%02d",
            fetch_time.hour,
            fetch_time.minute,
        )

    @callback
    def _promote_due_zone_change(self) -> bool:
        """Project the zone schedule onto today. Returns whether it changed.

        ``CONF_TARIFF_ZONES`` (with the Saturday, Sunday and holiday keys) is
        the materialized "valid today" layout, so promoting a due change is
        simply writing that projection back into the entry. Idempotent: with
        no schedule, or nothing due, it is a no-op, which is why it can run
        unconditionally at every setup.
        """
        schedule = self.config_entry.data.get(CONF_ZONE_SCHEDULE)
        if not schedule:
            return False
        current = day_rules.entry_layout(self.config_entry.data)
        due = zone_schedule.layout_for_day(
            schedule, current, dt_util.now().date()
        )
        if due == current:
            return False
        _LOGGER.info(
            "Scheduled tariff-zone change took effect - zones are now %s",
            due[zone_schedule.ZONES],
        )
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={**self.config_entry.data, **day_rules.layout_data(due)},
        )
        return True

    def _schedule_zone_switch(self) -> None:
        """Arm a timer for midnight of the next scheduled zone change."""
        if self._unsub_zone_switch:
            self._unsub_zone_switch()
            self._unsub_zone_switch = None

        next_day = zone_schedule.next_change_at(
            self.config_entry.data.get(CONF_ZONE_SCHEDULE),
            dt_util.now().date(),
        )
        if next_day is None:
            return

        self._unsub_zone_switch = async_track_point_in_time(
            self.hass,
            self._handle_zone_switch,
            dt_util.start_of_local_day(next_day),
        )
        _LOGGER.info(
            "Tariff zones switch automatically at midnight on %s",
            next_day.isoformat(),
        )

    @callback
    def _handle_zone_switch(self, now: datetime) -> None:
        """Promote the scheduled layout at midnight and rebuild the sensors.

        The reload is what turns the new layout into the new sensor set, and
        it unloads this very coordinator — so it must not run inside this
        callback. Handing it to the event loop as its own task lets this one
        finish first. The fresh setup re-arms the timer for whatever change
        comes after this one.
        """
        self._unsub_zone_switch = None
        if not self._promote_due_zone_change():
            # Nothing actually moved (the schedule was edited between arming
            # and firing) — just re-arm for the next one.
            self._schedule_zone_switch()
            return
        self.hass.async_create_task(
            self.hass.config_entries.async_reload(self.config_entry.entry_id)
        )

    async def _handle_fetch_time(self, now: datetime) -> None:
        """Start the daily fetch; in the stand-in hour only if its time was skipped."""
        fetch_hour = self._configured_fetch_time().hour
        an_hour_ago = dt_util.as_local(dt_util.as_utc(now) - timedelta(hours=1))
        if dt_util.as_local(now).hour == fetch_hour or an_hour_ago.hour != fetch_hour:
            await self._handle_daily_fetch(now)

    async def _handle_daily_fetch(self, now: datetime) -> None:
        """Handle the scheduled daily fetch.

        Both ConfigEntryAuthFailed and UpdateFailed are caught here because
        this callback runs outside of DataUpdateCoordinator's own update
        cycle (we use async_track_time_change instead of update_interval),
        so HA would not automatically translate auth failures into a reauth
        flow — we have to trigger it explicitly.
        """
        _LOGGER.info("Starting scheduled daily SMGW data fetch")
        # A retry from the previous day must never overlap the regular run.
        self._cancel_retry()
        self._retry_attempt = 0
        # Pin the target day for the whole retry chain. Recomputing
        # "yesterday" per attempt would silently switch days once a chain
        # crosses midnight (possible with a late configured fetch time), and
        # the originally missing day would then never be fetched at all.
        target_date = dt_util.as_local(now).date() - timedelta(days=1)
        try:
            await self._run_fetch_with_retry(target_date)
        finally:
            # Export files outlive their one-hour links until this daily pass.
            # It runs whatever the fetch's outcome — a day with a gateway
            # outage is no reason to keep yesterday's exports — and costs no
            # extra timer.
            await async_remove_expired_exports(self.hass)

    async def _run_fetch_with_retry(self, target_date: date) -> None:
        """Run the daily fetch for ``target_date``, retrying on failure."""
        try:
            published = await self._async_do_daily_fetch(target_date)
        except ConfigEntryAuthFailed as err:
            # Never retry a rejected login: the credentials will not become
            # correct on their own, and repeated failed logins risk locking
            # the HAN account. The reauth flow is the only sane answer.
            _LOGGER.error(
                "Authentication failed during scheduled fetch, "
                "starting reauth flow: %s", err,
            )
            self.config_entry.async_start_reauth(self.hass)
        except UpdateFailed as err:
            self._schedule_retry(err, target_date)
        else:
            if self._retry_attempt and self._unsub_retry is None:
                if published:
                    _LOGGER.info(
                        "SMGW data fetch for %s succeeded on retry %d",
                        target_date, self._retry_attempt,
                    )
                else:
                    # Nothing was fetched — the day is already covered or has
                    # been superseded by newer values. Reporting "succeeded"
                    # here would misrepresent what happened.
                    _LOGGER.info(
                        "Retry chain for %s stopped after %d attempts: "
                        "nothing left to fetch",
                        target_date, self._retry_attempt,
                    )
            self._retry_attempt = 0

        # Every path lands here - success, auth failure and a scheduled
        # retry alike - so the staleness check sees each outcome once.
        await self._async_check_data_gap()

    async def _async_check_data_gap(self) -> None:
        """Warn about days that are missing for good.

        Runs after every fetch attempt and once at startup (a persistent
        notification does not survive a restart, so it has to be re-set).
        Unlike the repair issues this deliberately does NOT clear itself:
        Home Assistant cannot insert statistics retroactively, so a
        skipped day stays skipped even once the gateway is healthy again.
        A notice that vanished on recovery would hide exactly the
        permanent loss the user needs to know about.
        """
        stored_date = self.data.get(SENSOR_DATE) if self.data else None
        if not stored_date:
            # Nothing ever fetched. An empty setup already fails with
            # ConfigEntryNotReady, which HA surfaces on its own.
            return
        try:
            last_date = date.fromisoformat(str(stored_date))
        except ValueError:
            return

        yesterday = dt_util.now().date() - timedelta(days=1)
        missed = (yesterday - last_date).days
        if missed < STALE_DAYS_THRESHOLD:
            return

        placeholders = {
            "days": str(missed),
            "last_date": self._fmt_date(last_date),
            "first_missing": self._fmt_date(
                last_date + timedelta(days=1)
            ),
            "last_missing": self._fmt_date(yesterday),
        }
        title, message = await self._async_data_gap_text(placeholders)
        persistent_notification.async_create(
            self.hass,
            message,
            title=title,
            notification_id=self._data_gap_notification_id,
        )

    async def _async_data_gap_text(
        self, placeholders: dict[str, str]
    ) -> tuple[str, str]:
        """Return the localized title and body for the staleness notice.

        Persistent notifications take plain strings, so the text is pulled
        from the same ``issues`` block the repairs use and formatted here.
        """
        prefix = f"component.{DOMAIN}.issues.{NOTIFY_DATA_GAP}."
        strings = await self._async_strings("issues")

        title = strings.get(f"{prefix}title") or _DATA_GAP_FALLBACK_TITLE
        body = (
            strings.get(f"{prefix}description") or _DATA_GAP_FALLBACK_BODY
        )
        try:
            return title, body.format(**placeholders)
        except (KeyError, IndexError):
            # Placeholder mismatch in a translation - an unformatted
            # message still beats no message at all.
            return title, body

    async def _async_strings(self, category: str) -> dict[str, str]:
        """This integration's translations of one category, or none."""
        try:
            return await translation.async_get_translations(
                self.hass, self.hass.config.language, category, {DOMAIN}
            )
        except Exception as err:
            # A text lookup must never cost us the notice itself.
            _LOGGER.debug("Translation lookup (%s) failed: %s", category, err)
            return {}

    async def _async_reason(self, err: SmgwClientError) -> str:
        """Why a fetch failed, in the reader's language.

        Repair placeholders are plain strings substituted as they are, so the
        reason (which itself has placeholders, among them the step of the
        conversation with the gateway) is formatted here. Without a reason,
        or when the lookup fails, the English message stands in.
        """
        if not err.reason:
            return str(err)
        strings = await self._async_strings("exceptions")
        prefix = f"component.{DOMAIN}.exceptions."
        template = strings.get(f"{prefix}{err.reason}.message")
        if not template:
            return str(err)
        placeholders = dict(err.placeholders)
        if step := placeholders.get("step"):
            placeholders["step"] = strings.get(
                f"{prefix}step_{step}.message", step
            )
        try:
            return template.format(**placeholders)
        except (KeyError, IndexError, ValueError):
            return str(err)

    def _fmt_date(self, value: date | str | None) -> str:
        """Render a date the way the reader's language writes it.

        Repair texts and notifications are plain strings substituted on
        the server, so the ISO form the gateway and the store use would
        otherwise reach the user unchanged - and 2026-09-09 is not how a
        German reader expects a date. Only the shipped languages are
        handled; anything else keeps the unambiguous ISO form.
        """
        if value is None:
            return "—"
        if isinstance(value, str):
            try:
                value = date.fromisoformat(value)
            except ValueError:
                return value
        if self.hass.config.language.startswith("de"):
            return value.strftime("%d.%m.%Y")
        return value.isoformat()

    def _fmt_clock(self, value: datetime, day: date) -> str:
        """The time of a reading of ``day``: "17:00", its closing one "24:00".

        A time beyond the day carries its date.
        """
        if value.date() == day:
            return f"{value:%H:%M}"
        if value.date() == day + timedelta(days=1) and value.time() < time(0, 1):
            return "24:00"
        return f"{self._fmt_date(value.date())}, {value:%H:%M}"

    def _fmt_kwh(self, value: float) -> str:
        """Render a meter value with four decimals and the reader's comma."""
        text = f"{value:.4f}"
        if self.hass.config.language.startswith("de"):
            return text.replace(".", ",")
        return text

    def _fmt_last_success(self, value: str | None) -> str:
        """The last fetched day for the no-data notice, or that there is none.

        A setup whose very first fetch finds no values has no such day, and
        a bare "—" there reads like a glitch.
        """
        if value:
            return self._fmt_date(value)
        if self.hass.config.language.startswith("de"):
            return "noch kein Tag"
        return "no day yet"

    def _raise_fetch_issue(
        self, translation_key: str, placeholders: dict[str, str]
    ) -> None:
        """Create or update the fetch-failed repair issue of this entry."""
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._fetch_issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=translation_key,
            translation_placeholders=placeholders,
        )

    def _next_scheduled_fetch(self, now: datetime) -> datetime:
        """Return when the regular daily fetch is next due."""
        fetch_time = self._configured_fetch_time()
        candidate = now.replace(
            hour=fetch_time.hour,
            minute=fetch_time.minute,
            second=0,
            microsecond=0,
        )
        if candidate <= now:
            candidate += timedelta(days=1)
        return candidate

    def _schedule_retry(self, err: UpdateFailed, target_date: date) -> None:
        """Schedule the next attempt after a failed fetch, if one still fits.

        Retries stop once the regular fetch is due again — that run supersedes
        them, and it targets a different day anyway once midnight has passed.
        Note the data itself is never lost: the SMGW keeps 15-24 months, so a
        missed day stays retrievable through the export.
        """
        delays = RETRY_DELAYS_MINUTES
        delay = delays[min(self._retry_attempt, len(delays) - 1)]
        now = dt_util.now()
        reason, detail = _reason_and_detail(err)

        if now + timedelta(minutes=delay) >= self._next_scheduled_fetch(now):
            _LOGGER.error(
                "SMGW data fetch for %s still failing after %d retries and "
                "the next scheduled fetch is due — giving up. That day stays "
                "missing from the sensors; the readings may still be in "
                "the gateway, in which case the export service can "
                "retrieve them. Last error: %s",
                target_date, self._retry_attempt, err,
            )
            self._raise_fetch_issue(
                ISSUE_FETCH_FAILED,
                {
                    "date": self._fmt_date(target_date),
                    "attempts": str(self._retry_attempt),
                    "reason": reason,
                    "detail": detail,
                },
            )
            self._retry_attempt = 0
            return

        self._retry_attempt += 1
        # Only the first failure is loud: a gateway that is down all day would
        # otherwise fill the log with a dozen identical error lines.
        log = _LOGGER.error if self._retry_attempt == 1 else _LOGGER.debug
        log(
            "Daily fetch for %s failed (%s) — retry %d in %d minutes",
            target_date, err, self._retry_attempt, delay,
        )
        # Raised on the very first failure - the user should see a problem
        # while it is happening, not only once we have given up - and
        # refreshed on every further attempt so the countdown stays true.
        # Same issue_id, so this is one entry that updates, not a stack.
        self._raise_fetch_issue(
            ISSUE_FETCH_RETRYING,
            {
                "date": self._fmt_date(target_date),
                "attempt": str(self._retry_attempt),
                "minutes": str(delay),
                "reason": reason,
                "detail": detail,
            },
        )
        self._unsub_retry = async_call_later(
            self.hass,
            delay * 60,
            partial(self._handle_retry, target_date=target_date),
        )

    async def _handle_retry(
        self, _now: datetime, *, target_date: date
    ) -> None:
        """Run a retry attempt after the scheduled delay."""
        self._unsub_retry = None
        _LOGGER.debug(
            "Retrying SMGW data fetch for %s (attempt %d)",
            target_date, self._retry_attempt,
        )
        await self._run_fetch_with_retry(target_date)

    def _cancel_retry(self) -> None:
        """Drop a pending retry timer, if any."""
        if self._unsub_retry:
            self._unsub_retry()
            self._unsub_retry = None

    async def _async_do_daily_fetch(
        self, target_date: date | None = None
    ) -> bool:
        """Fetch one day's values — ``target_date``, or yesterday by default.

        The retry chain passes an explicit day so it keeps recovering the day
        it started for even if it runs past midnight.

        Returns whether values were actually published, so a caller can tell a
        real success from a skip instead of reporting both as "succeeded".
        """
        yesterday = target_date or dt_util.now().date() - timedelta(days=1)
        # Around New Year the year window of the holiday cache moves on; the
        # check is a cache lookup unless something is actually missing.
        await self.async_preload_holidays()

        # Skip if we already have data for yesterday with the same zones.
        # Resolved for the TARGET day, so a retry chain or a catch-up fetch
        # that runs after a scheduled change still uses the layout that was
        # valid on the day being fetched.
        zones_config = self.zones_config_for(yesterday)

        if (
            self.data
            and self.data.get(SENSOR_DATE) == yesterday.isoformat()
            and self.data.get("_tariff_zones") == zones_config
            # Withheld per-zone values (see async_setup) are not "already have".
            and slot_key(1) in self.data
        ):
            _LOGGER.debug(
                "Already have data for %s, skipping fetch", yesterday
            )
            return False

        # Never move the sensors backwards in time. A retry chain pinned to an
        # older day can outlive a manual refresh that already published a newer
        # one (needs a late fetch time plus a midnight crossing). Publishing the
        # older day afterwards would make the TOTAL_INCREASING meter sensors
        # decrease, which Home Assistant reads as a meter swap and books the
        # difference as consumption in the long-term statistics.
        stored_date = self.data.get(SENSOR_DATE) if self.data else None
        if stored_date and stored_date > yesterday.isoformat():
            _LOGGER.info(
                "Sensors already hold %s, which is newer than the requested "
                "%s — skipping so the meter readings never go backwards",
                stored_date, yesterday,
            )
            return False

        # Pass the configured meter id so SMGWs that expose multiple meters
        # in their dropdown query the correct one. Legacy entries created
        # before multi-meter support still have CONF_METER_ID populated
        # (it was always written during setup), so behaviour is unchanged
        # for them: their meter id matches the only / first dropdown option.
        target_meter_id = self.config_entry.data.get(CONF_METER_ID)

        try:
            daily_data = await self._client.async_fetch_daily_data(
                yesterday,
                zones=self.tariff_zones_for(yesterday),
                target_meter_id=target_meter_id,
                known_registers=self.known_registers,
            )
        except SmgwAuthError as err:
            raise ConfigEntryAuthFailed(
                f"Authentication failed: {err}"
            ) from err
        except SmgwDayNotClosedError as err:
            self._wait_for_closing(yesterday, err)
            return False
        except SmgwNoDataError as err:
            # The gateway responded fine but has no usable daily values for
            # yesterday — e.g. a frozen meter after an account/meter swap. This
            # is NOT an auth or connection failure: do not trigger reauth, do not
            # crash, and keep any existing sensor values. Surface it as a
            # self-healing HA repair issue plus a clearly distinct log line.
            last_date = self.data.get(SENSOR_DATE) if self.data else None
            _LOGGER.warning(
                "SMGW returned no daily values for %s "
                "(last successful day: %s): %s",
                yesterday, last_date or "none yet", err,
            )
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._no_data_issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_NO_RECENT_DATA,
                translation_placeholders={
                    "date": self._fmt_date(yesterday),
                    "device": self._device_label,
                    "last_date": self._fmt_last_success(last_date),
                },
            )
            # The gateway answered, so a pending connection notice is
            # stale now - even though this day could not be computed. The
            # configured meter was found, too.
            ir.async_delete_issue(self.hass, DOMAIN, self._fetch_issue_id)
            ir.async_delete_issue(self.hass, DOMAIN, self._meter_issue_id)
            return False
        except SmgwMeterMissingError as err:
            # A replaced meter does not come back within hours, so no retry
            # chain: its own notice names both meters and the way out, and
            # the next scheduled fetch looks again.
            _LOGGER.warning(
                "Configured meter %s is not in the SMGW's meter list "
                "(available: %s); no retries until the next scheduled fetch",
                err.configured, ", ".join(err.available),
            )
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._meter_issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=(
                    ISSUE_METER_MISSING
                    if len(err.available) == 1
                    else ISSUE_METER_MISSING_SEVERAL
                ),
                translation_placeholders={
                    "configured": err.configured,
                    "available": ", ".join(err.available),
                },
            )
            ir.async_delete_issue(self.hass, DOMAIN, self._fetch_issue_id)
            return False
        except SmgwClientError as err:
            raise FetchFailed(
                f"Failed to fetch SMGW data for {yesterday}: {err}",
                reason=await self._async_reason(err),
                detail=err.detail,
            ) from err
        finally:
            self.async_note_gateway()

        # A successful fetch clears any prior "no recent data" repair issue
        # (idempotent: a no-op when none exists).
        ir.async_delete_issue(self.hass, DOMAIN, self._no_data_issue_id)
        # ... and the retrying / gave-up one, whichever state it is in ...
        ir.async_delete_issue(self.hass, DOMAIN, self._fetch_issue_id)
        # ... and the one about a missing meter.
        ir.async_delete_issue(self.hass, DOMAIN, self._meter_issue_id)

        day_layout = self._layout_for(yesterday)
        data = self._daily_data_to_dict(
            daily_data,
            self._slot_zone_names,
            day_slots=day_rules.zone_slots(
                day_layout[zone_schedule.ZONES],
                day_layout[zone_schedule.SATURDAY],
                day_layout[zone_schedule.SUNDAY],
            ),
        )

        # Store the tariff-zone definition alongside data for change detection
        data["_tariff_zones"] = zones_config
        # The sensor set these values were filled for: decides whether they
        # still fit the sensors after a restart.
        data["_slot_zone_names"] = self._slot_zone_names

        # Remember every register the meter delivered, also through the
        # placeholders the gateway lists for a missing quarter hour.
        self._known_registers |= {
            reading.obis_code for reading in daily_data.raw_readings
        }

        # Persist to store
        await self._store.async_save(
            {
                **data,
                _REGISTERS_KEY: {
                    "meter": target_meter_id,
                    "obis": sorted(self._known_registers),
                },
            }
        )

        def _kwh(value: float | None) -> str:
            return f"{value:.4f} kWh" if value is not None else "unknown"

        _LOGGER.info(
            "Successfully fetched SMGW data for %s: "
            "Import total=%s (%s), Export total=%s",
            yesterday,
            _kwh(daily_data.daily_import_total),
            ", ".join(
                f"{name}={_kwh(val)}"
                for name, val in daily_data.zone_totals.items()
            ),
            _kwh(daily_data.daily_export_total),
        )

        # Update coordinator data (triggers sensor updates)
        previous = self.data or {}
        self.async_set_updated_data(data)
        # A register that is gone for good would otherwise leave a new notice
        # every night; the first one says it all.
        already_told = not daily_data.interpolated and any(
            all(m.obis_code == obis for m in daily_data.missing)
            and data[closing] is None
            and closing in previous
            and previous[closing] is None
            for obis, closing in (
                (OBIS_IMPORT, SENSOR_METER_CONSUMPTION_PREV_DAY_CLOSE),
                (OBIS_EXPORT, SENSOR_METER_FEEDIN_PREV_DAY_CLOSE),
            )
        )
        if not already_told:
            await self._async_notify_reading_gap(daily_data, data)
        return True

    def _wait_for_closing(self, day: date, err: SmgwDayNotClosedError) -> None:
        """Ask again shortly: the day's closing reading may still arrive.

        Not a failure, so there is no notice and no error in the log. It ends
        by itself: once midnight is two hours ago the client no longer waits
        and the day is published with what there is.
        """
        _LOGGER.info(
            "%s — asking again in %d minutes", err, CLOSING_WAIT_MINUTES
        )
        # The gateway answered, so a pending connection notice is stale.
        ir.async_delete_issue(self.hass, DOMAIN, self._fetch_issue_id)
        ir.async_delete_issue(self.hass, DOMAIN, self._meter_issue_id)
        self._cancel_retry()
        self._unsub_retry = async_call_later(
            self.hass,
            CLOSING_WAIT_MINUTES * 60,
            partial(self._handle_retry, target_date=day),
        )

    async def _async_notify_reading_gap(
        self, daily_data: DailyData, data: dict[str, Any]
    ) -> None:
        """Tell the user which readings the gateway lacks, and what follows.

        Two texts: every gap was interpolated and the sensors are complete, or
        some sensors stay unknown. Both name the gateway first and the sensors
        second, so "complete" cannot be read as a statement about the
        gateway's data. A day with every reading leaves no notice.
        """
        if not daily_data.interpolated and not daily_data.missing:
            return
        strings = {
            **await self._async_strings("exceptions"),
            **await self._async_strings("issues"),
        }

        def fill(key: str, path: str, placeholders: dict[str, str]) -> str:
            for template in (
                strings.get(f"component.{DOMAIN}.{path}"),
                _READING_GAP_FALLBACK[key],
            ):
                try:
                    if template:
                        return template.format(**placeholders)
                except (KeyError, IndexError, ValueError):
                    continue
            return key

        def phrase(key: str, **placeholders: str) -> str:
            return fill(key, f"exceptions.{key}.message", placeholders)

        def text(part: str, **placeholders: str) -> str:
            return fill(f"{notice}.{part}", f"issues.{notice}.{part}", placeholders)

        def register(obis: str) -> str:
            return phrase(
                "gap_register_export" if obis == OBIS_EXPORT
                else "gap_register_import"
            )

        def clock(moment: datetime) -> str:
            return self._fmt_clock(moment, daily_data.date)

        common = {
            "device": self._device_label,
            "date": self._fmt_date(daily_data.date),
        }
        readings = "\n".join(
            phrase(
                "gap_reading",
                time=clock(reading.timestamp),
                register=register(reading.obis_code),
                value=self._fmt_kwh(reading.value),
                deviation=self._fmt_kwh(reading.max_deviation),
            )
            for reading in daily_data.interpolated
        )
        estimated = self._sensor_names(data.get(DATA_INTERPOLATED, {}))

        if not daily_data.missing:
            notice = TEXT_GAP_INTERPOLATED
            count = str(len(daily_data.interpolated))
            number = "one" if count == "1" else "many"
            title = text(
                "title", **common, count=phrase(f"gap_count_{number}", count=count)
            )
            body = text(
                "description",
                **common,
                intro=phrase(f"gap_intro_{number}", count=count),
                readings=readings,
                sensors=estimated,
            )
        else:
            notice = TEXT_GAP_INCOMPLETE

            def gap(missing: MissingReading) -> str:
                first, last = missing.first, missing.last
                if first is None and last is None:
                    return phrase("gap_all_day")
                if last is None:
                    return phrase("gap_from", first=clock(first))
                if first is None:
                    return phrase("gap_until", last=clock(last))
                if first == last:
                    return phrase("gap_at", first=clock(first))
                return phrase("gap_between", first=clock(first), last=clock(last))

            # Name the register only if the other one has readings in the gap.
            registers = {m.obis_code for m in daily_data.missing}
            what = phrase("gap_what_all")
            if len(registers) == 1 and any(
                r.obis_code not in registers
                and (m.first or r.timestamp) <= r.timestamp <= (m.last or r.timestamp)
                for m in daily_data.missing
                for r in measured_readings(daily_data.raw_readings)
            ):
                what = phrase("gap_what_register", register=register(*registers))
            reasons = dict.fromkeys(
                phrase(
                    "gap_reason_repeated_hour" if m.in_repeated_hour
                    else "gap_reason_long"
                )
                for m in daily_data.missing
            )
            title = text("title", **common)
            body = text(
                "description",
                **common,
                gaps=reduce(
                    lambda first, last: phrase("gap_and", first=first, last=last),
                    dict.fromkeys(gap(m) for m in daily_data.missing),
                ),
                what=what,
                sensors=self._sensor_names(
                    key for key, value in data.items()
                    if value is None and not key.startswith("_")
                ),
                reason="\n\n".join(reasons),
            )
            if daily_data.interpolated:
                body += "\n\n" + phrase(
                    "gap_also_interpolated", readings=readings, sensors=estimated
                )

        persistent_notification.async_create(
            self.hass,
            body,
            title=title,
            notification_id=reading_gap_notification_id(
                self.config_entry.entry_id, daily_data.date
            ),
        )

    def _sensor_names(self, keys: Iterable[str]) -> str:
        """The names the user sees for these sensor keys, comma separated.

        From the entity registry, because the first fetch after a restart runs
        before the sensors have a state. A sensor that is not registered yet
        (first setup) is named by its zone, or by its key.
        """
        registry = er.async_get(self.hass)
        slug = device_slug(self.config_entry.data.get(CONF_INSTANCE_ID, 1))
        zones = {slot_key(n): name for name, n in self._slot_zone_names.items()}
        names: list[str] = []
        for key in keys:
            entity_id = registry.async_get_entity_id(
                "sensor", DOMAIN, f"{slug}_{key}"
            )
            entry = registry.async_get(entity_id) if entity_id else None
            name = (entry.name or entry.original_name) if entry else None
            names.append(name or zones.get(key, key))
        return ", ".join(names) or "—"

    async def _async_update_data(self) -> dict[str, Any]:
        """Called for manual refreshes from the UI."""
        await self._async_do_daily_fetch()
        return self.data if self.data is not None else {}

    @property
    def _device_label(self) -> str:
        """The device name for a notice; several entries need telling apart."""
        return self.device_name or DEFAULT_DEVICE_NAME

    @property
    def _no_data_issue_id(self) -> str:
        """Unique repair issue id for the 'no recent data' issue of this entry."""
        return no_data_issue_id(self.config_entry.entry_id)

    @property
    def _fetch_issue_id(self) -> str:
        """Unique repair issue id for the "fetch failed" issue of this entry."""
        return fetch_issue_id(self.config_entry.entry_id)

    @property
    def _meter_issue_id(self) -> str:
        """Unique repair issue id for the "meter not found" issue."""
        return meter_issue_id(self.config_entry.entry_id)

    @property
    def _data_gap_notification_id(self) -> str:
        """Unique persistent-notification id for this entry."""
        return data_gap_notification_id(self.config_entry.entry_id)

    @property
    def target_meter_id(self) -> str | None:
        """The configured meter id for this entry (one meter per entry)."""
        return self.config_entry.data.get(CONF_METER_ID)

    @property
    def known_registers(self) -> frozenset[str]:
        """The registers (OBIS codes) the meter has delivered so far."""
        return frozenset(self._known_registers)

    @property
    def device_name(self) -> str | None:
        """The user-defined device label of this entry, if it has one."""
        name = (self.config_entry.data.get(CONF_DEVICE_NAME) or "").strip()
        return name or None

    def zones_config_for(self, day: date) -> list[dict[str, str]]:
        """The raw tariff-zone definition valid on ``day`` (JSON shape).

        Every day is split by the layout that was valid on THAT day, not by
        whatever is configured right now. That is what makes a scheduled
        change safe: the nightly run on 1 January fetches 31 December and
        still splits it by the old windows, even though the new ones are
        already active (see zone_schedule.py).

        The JSON shape survives the Store's round trip unchanged, so a plain
        ``==`` compares reliably for the change detection.
        """
        return day_rules.zones_for_day(self._layout_for(day), day)

    def _layout_for(self, day: date) -> dict[str, Any]:
        """The complete layout valid on ``day`` (dated schedule + day rules)."""
        return zone_schedule.layout_for_day(
            self.config_entry.data.get(CONF_ZONE_SCHEDULE),
            day_rules.entry_layout(self.config_entry.data),
            day,
        )

    def tariff_zones_for(self, day: date) -> TariffZones:
        """Tariff zones valid on ``day`` as parsed ``(time, name)`` pairs."""
        return [
            (time.fromisoformat(zone[ZONE_TIME]), zone[ZONE_NAME])
            for zone in self.zones_config_for(day)
        ]

    @property
    def _zones_config(self) -> list[dict[str, str]]:
        """The raw Mon-Fri tariff-zone definition valid today."""
        return self._layout_for(dt_util.now().date())[zone_schedule.ZONES]

    def _registers_from_store(
        self, registers: Any, stored: dict[str, Any]
    ) -> set[str]:
        """The registers the configured meter is known to have delivered.

        Only a list written for the meter configured now counts: after a
        meter swap the new meter starts from scratch. A store from before
        3.9.7 has no list yet; a positive closing reading there shows that
        the meter has the register, which covers the first day after the
        update. A meter without a register shows 0 there, and None stands
        for a day whose value was unknown.
        """
        if isinstance(registers, dict):
            if registers.get("meter") != self.config_entry.data.get(CONF_METER_ID):
                return set()
            return {str(obis) for obis in registers.get("obis") or ()}
        known: set[str] = set()
        for key, obis in (
            (SENSOR_METER_CONSUMPTION_PREV_DAY_CLOSE, OBIS_IMPORT),
            (SENSOR_METER_FEEDIN_PREV_DAY_CLOSE, OBIS_EXPORT),
        ):
            value = stored.get(key)
            if isinstance(value, (int, float)) and value > 0:
                known.add(obis)
        return known

    def _cached_split_is_current(self, stored: dict[str, Any]) -> bool:
        """Would today's configuration split the cached day the same way?"""
        try:
            day = date.fromisoformat(stored[SENSOR_DATE])
        except (KeyError, TypeError, ValueError):
            return False
        return stored.get("_tariff_zones") == self.zones_config_for(day)

    @property
    def _slot_zone_names(self) -> dict[str, int]:
        """Zone names with their slot numbers (same rule as the sensor setup)."""
        layout = self._layout_for(dt_util.now().date())
        return day_rules.zone_slots(
            layout[zone_schedule.ZONES],
            layout[zone_schedule.SATURDAY],
            layout[zone_schedule.SUNDAY],
        )

    @property
    def tariff_zones(self) -> TariffZones:
        """Tariff zones valid today, as parsed ``(time, name)`` pairs."""
        return self.tariff_zones_for(dt_util.now().date())

    def _holiday_modes_in_use(self) -> set[str]:
        """Every holiday setting the active layout or the schedule uses."""
        modes = {day_rules.holiday_mode(self.config_entry.data)}
        for item in zone_schedule.normalize(
            self.config_entry.data.get(CONF_ZONE_SCHEDULE)
        ):
            if zone_schedule.HOLIDAYS in item:
                modes.add(day_rules.normalize_holiday_mode(
                    item[zone_schedule.HOLIDAYS]
                ))
        return modes - {HOLIDAYS_OFF}

    async def async_preload_holidays(
        self, years: Iterable[int] | None = None
    ) -> None:
        """Load the holiday data off the event loop, if a rule needs it.

        The ``holidays`` library imports its country data on first use, which
        is blocking file I/O -- Home Assistant logs that as "Detected blocking
        call" and asks users to file a bug. Running the first use in the
        import executor (as HA's own holiday integration does) and keeping the
        result in a cache leaves the event loop only cache lookups. A no-op
        when no layout uses holidays or everything is loaded already.
        """
        modes = self._holiday_modes_in_use()
        if not modes:
            return
        if years is None:
            year = dt_util.now().year
            years = range(year - 2, year + 3)
        years = list(years)
        if day_rules.holidays_cached(modes, years):
            return
        await self.hass.async_add_import_executor_job(
            day_rules.preload_holidays, modes, years
        )

    def zone_resolver(self) -> Callable[[date], TariffZones]:
        """A pure ``day -> zones`` function, safe to hand to an executor.

        The export parses and aggregates off the event loop, so the resolver
        it uses must not reach into Home Assistant state. Snapshotting the
        schedule here keeps the returned closure self-contained — and pins
        the layout for the whole export, so a change promoted mid-run cannot
        split one half of the range differently from the other.
        """
        schedule = zone_schedule.normalize(
            self.config_entry.data.get(CONF_ZONE_SCHEDULE)
        )
        fallback = day_rules.entry_layout(self.config_entry.data)

        def resolve(day: date) -> TariffZones:
            layout = zone_schedule.layout_for_day(schedule, fallback, day)
            return [
                (time.fromisoformat(zone[ZONE_TIME]), zone[ZONE_NAME])
                for zone in day_rules.zones_for_day(layout, day)
            ]

        return resolve

    def zone_periods(
        self, first_day: date, last_day: date
    ) -> list[dict[str, Any]]:
        """The dated layouts covering a range, for the export's documentation."""
        fallback = day_rules.entry_layout(self.config_entry.data)
        return zone_schedule.periods_in_range(
            self.config_entry.data.get(CONF_ZONE_SCHEDULE),
            fallback[zone_schedule.ZONES],
            first_day,
            last_day,
            fallback_rules=fallback,
        )

    def zone_day_types(
        self, first_day: date, last_day: date
    ) -> list[tuple[str, list[dict[str, str]]]]:
        """Saturday/Sunday/holiday layouts in force in a range, for the export.

        Only day types that actually differ from the Mon-Fri layout by
        configuration are listed (an empty override means "same as Mon-Fri").
        A range crossing a scheduled change lists each period's rules, the
        label telling from which date they apply.
        """
        periods = self.zone_periods(first_day, last_day)
        result: list[tuple[str, list[dict[str, str]]]] = []
        for period in periods:
            suffix = (
                f" ab {period[zone_schedule.VALID_FROM]}"
                if len(periods) > 1
                else ""
            )
            weekday = period[zone_schedule.ZONES]
            saturday = period[zone_schedule.SATURDAY]
            sunday = period[zone_schedule.SUNDAY]
            mode = day_rules.normalize_holiday_mode(
                period[zone_schedule.HOLIDAYS]
            )
            if saturday:
                result.append(
                    (f"Samstag{suffix}", [dict(z) for z in saturday])
                )
            if sunday:
                result.append(
                    (f"Sonntag{suffix}", [dict(z) for z in sunday])
                )
            if mode != HOLIDAYS_OFF:
                result.append(
                    (
                        f"Feiertage {day_rules.holiday_label(mode)}{suffix}",
                        [dict(z) for z in (sunday or weekday)],
                    )
                )
        return result

    def holidays_in_range(self, first_day: date, last_day: date) -> list[date]:
        """The days of a range that are treated as holidays, for the export.

        Lets a reader compare the workbook with the price sheet. Each period
        counts by its own holiday setting. Only reads the holiday cache, so
        the caller preloads the years of the range first.
        """
        periods = self.zone_periods(first_day, last_day)
        starts = [
            date.fromisoformat(period[zone_schedule.VALID_FROM])
            for period in periods
        ]
        ends = [start - timedelta(days=1) for start in starts[1:]] + [last_day]
        days: list[date] = []
        for period, start, end in zip(periods, starts, ends):
            for year in range(start.year, end.year + 1):
                days.extend(
                    day
                    for day in day_rules.holiday_dates(
                        period[zone_schedule.HOLIDAYS], year
                    )
                    if start <= day <= end
                )
        return sorted(days)

    async def async_download_cms(
        self, from_dt: datetime, to_dt: datetime
    ) -> tuple[bytes, str | None]:
        """Download the signed CMS export for an arbitrary range (read-only)."""
        try:
            return await self._client.async_download_cms(
                from_dt, to_dt, target_meter_id=self.target_meter_id
            )
        except SmgwServerError as err:
            # The SMGW returns an HTTP error for a range it has no data for
            # (e.g. before commissioning) -> surface as a clean localized
            # "no data", not a raw connection/HTTP error. Logged with the
            # gateway's text, because the same status also meant "too much"
            # once (a whole year, 2026-10-03).
            _LOGGER.warning(
                "SMGW answered the export %s .. %s with an error, treated as "
                "no data: %s", from_dt, to_dt, err,
            )
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="no_data_in_range"
            ) from err
        except SmgwTimeoutError as err:
            _LOGGER.error(
                "SMGW did not answer the export %s .. %s in time: %s",
                from_dt, to_dt, err,
            )
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="cms_download_timeout",
                translation_placeholders={
                    "minutes": f"{CMS_EXPORT_READ_TIMEOUT_S / 60:g}"
                },
            ) from err
        except SmgwAuthError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="cms_auth_failed"
            ) from err
        except SmgwClientError as err:
            _LOGGER.error(
                "SMGW export %s .. %s failed: %s", from_dt, to_dt, err
            )
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="cms_download_failed"
            ) from err
        finally:
            self.async_note_gateway()

    async def async_export_log(
        self, from_dt: datetime, to_dt: datetime
    ) -> LogExportResult:
        """Download the signed consumer log for a range (read-only)."""
        try:
            return await self._client.async_export_log(from_dt, to_dt)
        except SmgwLogLimitError as err:
            # Not a fault: the range is simply too dense to split further.
            # The user can narrow it, so this is a validation-style message.
            _LOGGER.warning("Log export aborted: %s", err)
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="log_split_limit"
            ) from err
        except SmgwAuthError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="cms_auth_failed"
            ) from err
        except SmgwClientError as err:
            _LOGGER.error("Log export failed: %s", err)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="log_download_failed"
            ) from err
        finally:
            self.async_note_gateway()

    @property
    def firmware_version(self) -> str | None:
        """Gateway firmware: from the last login, else from the device page.

        After a restart the client has not logged in yet; the device registry
        still holds what the last login of the previous run reported.
        """
        if firmware := self._client.firmware_version:
            return firmware
        device = self._device_entry()
        return device.sw_version if device else None

    def _device_entry(self) -> dr.DeviceEntry | None:
        """This entry's device, looked up among the entry's own devices.

        Not ``async_get_device(identifiers=...)``: Home Assistant deprecated
        it (identifiers are no longer unique across config entries; it stops
        working in 2027.8). ``async_entries_for_config_entry`` exists in
        every version this integration supports.
        """
        instance_id = self.config_entry.data.get(CONF_INSTANCE_ID, 1)
        identifier = (DOMAIN, device_slug(instance_id))
        registry = dr.async_get(self.hass)
        return next(
            (
                device
                for device in dr.async_entries_for_config_entry(
                    registry, self.config_entry.entry_id
                )
                if identifier in device.identifiers
            ),
            None,
        )

    @property
    def gateway_id(self) -> str | None:
        """Gateway id (the SMGW's serial number), if known.

        From the last signed answer, else from the device page, where the
        previous run left it.
        """
        if gateway_id := self._client.gateway_id:
            return gateway_id
        device = self._device_entry()
        return normalize_gateway_id(device.serial_number) if device else None

    @callback
    def async_note_gateway(self) -> None:
        """Show the gateway's firmware and id on the device page.

        Runs after every gateway contact and once after the sensors are set
        up, so an update or a swap of the gateway shows up with the next
        contact. Firmware comes from the login page, the id from the
        signature of an export (the nightly fetch reads one while the id is
        unknown). Until the id is known the serial number stays empty: up to
        3.9.2 it held the meter number, which is shown by its own entity now.
        """
        device = self._device_entry()
        if device is None:
            return
        changes: dict[str, str | None] = {}
        firmware = self._client.firmware_version
        if firmware and device.sw_version != firmware:
            if device.sw_version:
                _LOGGER.info(
                    "SMGW firmware changed from %s to %s",
                    device.sw_version, firmware,
                )
            changes["sw_version"] = firmware
        gateway_id = self._client.gateway_id
        if gateway_id and device.serial_number != gateway_id:
            if normalize_gateway_id(device.serial_number):
                _LOGGER.info(
                    "SMGW id changed from %s to %s",
                    device.serial_number, gateway_id,
                )
            changes["serial_number"] = gateway_id
        elif device.serial_number and not normalize_gateway_id(
            device.serial_number
        ):
            changes["serial_number"] = None
        if changes:
            dr.async_get(self.hass).async_update_device(device.id, **changes)

    @staticmethod
    def _daily_data_to_dict(
        daily_data: DailyData,
        slots: dict[str, int] | None = None,
        day_slots: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """Convert DailyData to a flat dict for coordinator.data.

        Zone totals become ``daily_consumption_slot_{n}`` (n = the slot number,
        see day_rules.zone_slots); the absolute readings at the inner
        boundaries become ``meter_consumption_switch_{n}``.
        """
        data = {
            SENSOR_DATE: daily_data.date.isoformat(),
            SENSOR_DAILY_CONSUMPTION_TOTAL: daily_data.daily_import_total,
            SENSOR_DAILY_FEEDIN_TOTAL: daily_data.daily_export_total,
            # "Endstand Vortag" is the CLOSING reading of the fetched day
            # (next-day midnight boundary), not its opening reading — the
            # opening boundary is the close of the day BEFORE the fetched
            # day (issue #35).
            SENSOR_METER_CONSUMPTION_PREV_DAY_CLOSE: (
                daily_data.import_boundaries[-1]
            ),
            SENSOR_METER_FEEDIN_PREV_DAY_CLOSE: (
                daily_data.export_next_midnight
            ),
        }
        if slots is None:
            slots = {name: n for n, name in enumerate(daily_data.zone_totals, 1)}
        # Fill the sensors by zone NAME, not by position: with different
        # layouts per day type (e.g. Sunday = all NT) a zone that does not
        # occur on the fetched day simply consumed 0 kWh there.
        zone_of_slot: dict[int, str | None] = {n: name for name, n in slots.items()}
        if day_slots and not set(daily_data.zone_totals) <= set(slots):
            # The fetched day was split by a layout whose zone names are not
            # today's (a scheduled change renamed a zone, and this is the last
            # day of the old layout): the sensors are identified by number,
            # so each zone feeds the sensor it had under that layout.
            day_names = {n: name for name, n in day_slots.items()}
            zone_of_slot = {n: day_names.get(n) for n in slots.values()}
        for n, name in zone_of_slot.items():
            data[slot_key(n)] = daily_data.zone_totals.get(name, 0.0)
        for n, value in enumerate(daily_data.import_boundaries[1:-1], 1):
            data[switch_key(n)] = value

        # Which values rest on an interpolated reading, for the sensors.
        by_index = daily_data.interpolated_import
        by_side = daily_data.interpolated_export
        last = len(daily_data.import_boundaries) - 1
        sources = {
            SENSOR_DAILY_CONSUMPTION_TOTAL: [by_index.get(0), by_index.get(last)],
            SENSOR_DAILY_FEEDIN_TOTAL: [by_side.get(0), by_side.get(1)],
            SENSOR_METER_CONSUMPTION_PREV_DAY_CLOSE: [by_index.get(last)],
            SENSOR_METER_FEEDIN_PREV_DAY_CLOSE: [by_side.get(1)],
            **{
                slot_key(n): daily_data.interpolated_zones.get(name, [])
                for n, name in zone_of_slot.items()
            },
            **{switch_key(n): [by_index.get(n)] for n in range(1, last)},
        }
        interpolated = {
            key: [f"{r.timestamp:%Y-%m-%d %H:%M}" for r in readings if r is not None]
            for key, readings in sources.items()
            if data[key] is not None and any(r is not None for r in readings)
        }
        if interpolated:
            data[DATA_INTERPOLATED] = interpolated
        return data

    async def async_unload(self) -> None:
        """Clean up on unload."""
        self._cancel_retry()
        if self._unsub_time_listener:
            self._unsub_time_listener()
            self._unsub_time_listener = None
        if self._unsub_zone_switch:
            self._unsub_zone_switch()
            self._unsub_zone_switch = None
        await self._client.close()
