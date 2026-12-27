"""Constants for the SMGW HAN integration."""

from datetime import timedelta

DOMAIN = "smgw_han"

# Config flow keys
CONF_URL = "url"
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_UPDATE_TIME = "update_time"
CONF_TARIFF_ZONES = "tariff_zones"  # Ordered list of {"time": "HH:MM", "name": str}
# Dated zone layouts, see zone_schedule.py. Present only once a change has been
# scheduled; CONF_TARIFF_ZONES then holds the layout valid TODAY (its
# projection), so every existing consumer keeps reading one plain zone list.
CONF_ZONE_SCHEDULE = "zone_schedule"
# Optional per-day-type rules. CONF_TARIFF_ZONES then means "Monday to Friday";
# an empty / missing Saturday or Sunday list means "same as Mon-Fri".
# Like CONF_TARIFF_ZONES, these three keys are the projection of the layout
# valid TODAY. The dated source of truth is CONF_ZONE_SCHEDULE: each of its
# entries carries the weekday zones AND these day-type rules, so a later
# change of the Saturday times does not re-split earlier Saturdays.
CONF_TARIFF_ZONES_SATURDAY = "tariff_zones_saturday"
CONF_TARIFF_ZONES_SUNDAY = "tariff_zones_sunday"
# Which public holidays use the Sunday layout (precedence over Saturday, e.g.
# 3 October falling on a Saturday): HOLIDAYS_OFF (default), HOLIDAYS_NATIONAL
# (the holidays common to every German state) or the code of one federal
# state from HOLIDAY_STATES, whose own holidays count as well.
CONF_HOLIDAYS = "holidays"
# Form-only checkbox "different times for Saturday, Sunday and holidays". Not
# stored: it merely opens the extra setup step, and is derived from the stored
# rules when a form is shown again.
CONF_WEEKEND_OVERRIDE = "weekend_override"
HOLIDAYS_OFF = "off"
HOLIDAYS_NATIONAL = "national"
HOLIDAY_STATES = (
    "bw", "by", "be", "bb", "hb", "hh", "he", "mv",
    "ni", "nw", "rp", "sl", "sn", "st", "sh", "th",
)
# Form fields of the "schedule a zone change" options step (not stored as
# entry data — they are folded into CONF_ZONE_SCHEDULE on submit).
CONF_SCHEDULE_VALID_FROM = "valid_from"
CONF_SCHEDULE_DISCARD = "discard_pending"
# Legacy single-switch-time keys (config entry version 1). Only referenced by
# the v1 -> v2 entry migration in __init__.py; new entries store CONF_TARIFF_ZONES.
CONF_TARIFF_SWITCH_HOUR = "tariff_switch_hour"
CONF_TARIFF_SWITCH_MINUTE = "tariff_switch_minute"
CONF_METER_ID = "meter_id"  # Parsed from SMGW during setup
CONF_INSTANCE_ID = "instance_id"  # Per-entry counter (1, 2, ...) for stable entity / device slug
CONF_DEVICE_NAME = "device_name"  # Optional user-defined device label, overrides default
# Additional evaluation of an already configured meter + login: 2, 3, ... The
# first (primary) entry of a meter stores no view id at all, so its unique id
# stays "meter:user" exactly as before — no entry migration needed.
CONF_VIEW_ID = "view_id"

# Keys of one tariff-zone dict in CONF_TARIFF_ZONES
ZONE_TIME = "time"
ZONE_NAME = "name"

# Defaults
DEFAULT_URL = "https://192.168.100.100/cgi-bin/hanservice.cgi"
DEFAULT_UPDATE_TIME = "00:15:00"
DEFAULT_DEVICE_NAME = "PPC SMGW"
DEFAULT_TARIFF_SWITCH_HOUR = 5
DEFAULT_TARIFF_SWITCH_MINUTE = 0
# Two-zone default equivalent to the historical Octopus-Go setup. The zone
# names double as entity display names ("Tagesverbrauch Zeitfenster 1/2"),
# matching what pre-3.0 installations showed.
DEFAULT_TARIFF_ZONES = [
    {ZONE_TIME: "00:00", ZONE_NAME: "Zeitfenster 1"},
    {ZONE_TIME: "05:00", ZONE_NAME: "Zeitfenster 2"},
]

# Ready-made zone definitions offered as a starting point in setup and in the
# options flow. They are PREFILLED into the editable zone field and never
# stored without the user seeing them — supplier windows can change and may
# differ per contract, so the user always confirms (or corrects) them.
#
# Octopus Go / Intelligent Octopus Go share the same windows (cheap 00:00-05:00,
# standard for the rest of the day), so one template covers both.
#
# Octopus Heat has three price zones (as published by Octopus, 2026-07):
#   Niedrig  02:00-06:00 and 12:00-16:00
#   Standard 06:00-12:00, 16:00-18:00 and 21:00-02:00
#   Hoch     18:00-21:00
# The Standard window 21:00-02:00 crosses midnight; within the calendar-day
# frame it simply becomes two segments of the same name, which the zone
# summing rejoins — hence seven switch points for three sensors.
#
# A single-rate tariff has one price around the clock, so one zone covers the
# whole day: its sensor equals the daily total and no switch reading exists.
TARIFF_TEMPLATE_GO = "go"
TARIFF_TEMPLATE_HEAT = "heat"
TARIFF_TEMPLATE_FLAT = "flat"
TARIFF_TEMPLATE_CUSTOM = "custom"

TARIFF_TEMPLATES: dict[str, list[dict[str, str]]] = {
    TARIFF_TEMPLATE_GO: [
        {ZONE_TIME: "00:00", ZONE_NAME: "Go"},
        {ZONE_TIME: "05:00", ZONE_NAME: "Standard"},
    ],
    TARIFF_TEMPLATE_HEAT: [
        {ZONE_TIME: "00:00", ZONE_NAME: "Standard"},
        {ZONE_TIME: "02:00", ZONE_NAME: "Niedrig"},
        {ZONE_TIME: "06:00", ZONE_NAME: "Standard"},
        {ZONE_TIME: "12:00", ZONE_NAME: "Niedrig"},
        {ZONE_TIME: "16:00", ZONE_NAME: "Standard"},
        {ZONE_TIME: "18:00", ZONE_NAME: "Hoch"},
        {ZONE_TIME: "21:00", ZONE_NAME: "Standard"},
    ],
    TARIFF_TEMPLATE_FLAT: [
        {ZONE_TIME: "00:00", ZONE_NAME: "Standard"},
    ],
    # "Own times": the neutral two-zone default, shown so the format is
    # visible instead of leaving the user with an empty field.
    TARIFF_TEMPLATE_CUSTOM: DEFAULT_TARIFF_ZONES,
}

# Templates with different times at the weekend: each prefills the Mon-Fri
# zones AND the Saturday / Sunday rules of the extra setup step at once. The
# times are only an EXAMPLE of the common "HT on weekdays 06-22, shorter on
# Saturday, NT all Sunday" scheme; grid operators differ, so the user always
# checks them against their own price sheet.
TARIFF_TEMPLATE_WEEKEND = "weekend"

TARIFF_TEMPLATES_DAY_TYPES: dict[str, dict[str, list[dict[str, str]]]] = {
    TARIFF_TEMPLATE_WEEKEND: {
        CONF_TARIFF_ZONES: [
            {ZONE_TIME: "00:00", ZONE_NAME: "NT"},
            {ZONE_TIME: "06:00", ZONE_NAME: "HT"},
            {ZONE_TIME: "22:00", ZONE_NAME: "NT"},
        ],
        CONF_TARIFF_ZONES_SATURDAY: [
            {ZONE_TIME: "00:00", ZONE_NAME: "NT"},
            {ZONE_TIME: "06:00", ZONE_NAME: "HT"},
            {ZONE_TIME: "13:00", ZONE_NAME: "NT"},
        ],
        CONF_TARIFF_ZONES_SUNDAY: [
            {ZONE_TIME: "00:00", ZONE_NAME: "NT"},
        ],
    },
}


# OBIS codes
OBIS_IMPORT = "1-0:1.8.0"  # Verbrauch / Grid import
OBIS_EXPORT = "1-0:2.8.0"  # Einspeisung / Grid export

# Export services
SERVICE_EXPORT_READINGS = "export_readings"
SERVICE_EXPORT_PERIOD = "export_period"
ATTR_DEVICE_ID = "device_id"
ATTR_PERIOD = "period"
ATTR_FROM_DATETIME = "from_datetime"
ATTR_TO_DATETIME = "to_datetime"
ATTR_DOWNLOAD_CMS = "download_cms"
ATTR_WRITE_CSV = "write_csv"
ATTR_WRITE_XLSX = "write_xlsx"
# Client-side plausibility guard for the export start date: reject requests
# further back than ~24 months + the running month. This is NOT the SMGW's true
# retention — the gateway returns whatever it actually has (PPC handbook
# guarantees billing data for at least 15 months; MsbG expects 24 months of
# consumption history), and the aggregation tolerates missing days. Generous on
# purpose, mainly to catch year typos.
SMGW_HISTORY_DAYS = 760  # ~24 months + ~1 month margin (leap-safe)
# NOTE: the "from_too_old" message in strings/en/de hard-codes "760" — update it
# too if this number changes.
# Exports are written to <config>/<EXPORT_DIR>/<token>/ — deliberately NOT under
# www/, which Home Assistant serves without authentication as /local/. They are
# downloaded through an authenticated view instead (downloads.py), via links
# signed with async_sign_path that stop working after EXPORT_LINK_LIFETIME.
EXPORT_DIR = "smgw_han_exports"
EXPORT_URL = "/api/smgw_han/export"
EXPORT_LINK_LIFETIME = timedelta(hours=1)
# Releases up to 3.6.x wrote here; removed on startup so the files those
# versions left behind stop being publicly reachable.
LEGACY_WWW_EXPORT_DIR = ("www", "smgw_han_exports")

# Repair issues (homeassistant.helpers.issue_registry)
# translation_key for the "gateway delivered no recent daily data" repair. The
# per-entry issue_id is built in the coordinator as f"{ISSUE_NO_RECENT_DATA}_{entry_id}".
ISSUE_NO_RECENT_DATA = "no_recent_data"

# translation_key for the repair raised while a failed nightly fetch is still
# being retried, and again — same issue_id, different text — once the retry
# chain has given up. One id so the entry updates in place instead of
# stacking two notices for one outage. Both clear on the next success.
ISSUE_FETCH_RETRYING = "fetch_retrying"
ISSUE_FETCH_FAILED = "fetch_failed"

# translation_keys for the repair raised when the configured meter is no
# longer in the gateway's meter list (typically a replaced meter). No retry
# chain: the meter does not come back within hours. The text depends on how
# many meters the gateway now offers, because only a single one can be taken
# over in the options; the issue_id is the same for both.
ISSUE_METER_MISSING = "meter_missing"
ISSUE_METER_MISSING_SEVERAL = "meter_missing_several"

# translation_key ("exceptions" block) for the reason shown on the
# integration card when the first fetch fails and setup is retried.
EXC_SETUP_FETCH_FAILED = "setup_fetch_failed"

# Persistent notification (sidebar bell) for the catch-all staleness check.
# Deliberately NOT a repair issue: repairs clear themselves on the next
# success, but the skipped days never come back — HA cannot insert
# statistics retroactively. A signal that vanishes on recovery would hide a
# permanent data loss, so this one stays until the user dismisses it.
NOTIFY_DATA_GAP = "data_gap"

# Persistent notification for a day with missing quarter-hour readings: which
# ones were interpolated, which values stay unknown. Like the staleness notice
# it stays until the user dismisses it - the day keeps its estimated value, and
# neither the sensor history nor the statistics can mark it as one.
NOTIFY_READING_GAP = "reading_gap"
# Its two texts: every gap bridged, or some values left unknown.
TEXT_GAP_INTERPOLATED = "reading_gap_interpolated"
TEXT_GAP_INCOMPLETE = "reading_gap_incomplete"
# How many days back the notices of a removed entry are taken down.
READING_GAP_CLEANUP_DAYS = 14

# Wait between two attempts while the day's closing reading is still missing
# and nothing follows it yet (minutes; one step of the gateway's grid).
CLOSING_WAIT_MINUTES = 15

# Missed days before the staleness notification fires. NOT 1: after a normal
# nightly run the last successful day IS yesterday, and the single-missed-day
# case is already covered by ISSUE_FETCH_FAILED at the moment the retry chain
# gives up. Firing at 1 would duplicate that same event on two surfaces; at 2
# this escalates the day after instead, and still catches failure modes that
# bypass the retry path entirely.
STALE_DAYS_THRESHOLD = 2

# Retry schedule for a failed nightly fetch (minutes after the previous try).
# Short at first to ride out a brief network hiccup, then wide so a fault the
# user only notices in the morning (crashed router, unplugged switch) is picked
# up automatically within about two hours of them fixing it. The last value
# repeats until the next scheduled fetch is due.
#
# Scheduling a callback hours ahead costs nothing in HA; the only real budget
# is SMGW requests (5 per attempt). Even a full day of retries stays an order
# of magnitude below the fixed-interval polling that has locked users out of
# their gateways.
RETRY_DELAYS_MINUTES = (15, 30, 60, 120)

# Store
# v5: configurable tariff zones (slot/switch keys depend on the zone config).
# v6: "Endstand Vortag" sensors switched from anchor A to anchor C (issue
# #35, fixed on main as v2.6.0 with store v5) — the bump forces one refetch
# so the corrected value appears immediately after the update, including on
# the upgrade path v2.6.0 (store 5) -> v3.0.0 (store 6).
STORE_VERSION = 6

# Sensor keys (used in coordinator.data dict)
SENSOR_DAILY_CONSUMPTION_TOTAL = "daily_consumption_total"
SENSOR_DAILY_FEEDIN_TOTAL = "daily_feedin_total"
SENSOR_METER_CONSUMPTION_PREV_DAY_CLOSE = "meter_consumption_prev_day_close"
SENSOR_METER_FEEDIN_PREV_DAY_CLOSE = "meter_feedin_prev_day_close"
SENSOR_DATE = "date"

# coordinator.data key: sensor key -> times of the interpolated readings its
# value depends on ("2026-12-26 17:00"). Absent on a day without any.
DATA_INTERPOLATED = "_interpolated"
# State attribute the sensors show those times under.
ATTR_INTERPOLATED_READINGS = "interpolated_readings"


# Zone names that only occur on Saturday or Sunday are numbered from here on, so
# a new Mon-Fri name cannot push them onto another sensor. The 15-minute grid
# allows at most 96 zones a day, so the two ranges cannot meet.
WEEKEND_SLOT_BASE = 100


def device_slug(instance_id: int) -> str:
    """Device identifier and unique-id prefix of one config entry."""
    return f"smgw_meter{instance_id}"


def slot_key(n: int) -> str:
    """Sensor key of the daily consumption value for tariff zone ``n`` (1-based).

    ``n`` is the zone's position by first appearance in the configured zone
    list, so existing 2-zone installations keep their slot_1/slot_2 history.
    Names that only occur on Saturday or Sunday count from WEEKEND_SLOT_BASE
    (see day_rules.zone_slots).
    """
    return f"daily_consumption_slot_{n}"


def switch_key(n: int) -> str:
    """Sensor key of the absolute meter reading at inner boundary ``n`` (1-based)."""
    return f"meter_consumption_switch_{n}"
