"""Client for communicating with PPC Smart Meter Gateway via HAN interface."""

from __future__ import annotations

import asyncio
import html
import logging
import math
import re
import urllib.parse
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from time import monotonic
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

from .const import OBIS_EXPORT, OBIS_IMPORT
from .gateway_id import gateway_id_from_cms

_LOGGER = logging.getLogger(__name__)

# Daily deltas on a cumulative register can come out marginally negative from
# rounding of the 4-decimal gateway values; anything within this band is
# clamped to 0. A delta below -NEGATIVE_TOLERANCE_KWH is real data corruption
# (meter swap/reset, mis-attributed reading) and rejects the whole day.
NEGATIVE_TOLERANCE_KWH = 0.001

# The gateway loses the reading of a quarter hour that falls into its self-test,
# which it starts by itself every 28 days (about two minutes, with a restart).
# Such a reading is interpolated from its neighbours as long as no more than
# this many readings are missing in a row: rule MVE024 of the VDE FNN guideline
# on substitute values (supplement to VDE-AR-N 4400, version 1.0, Dec 2026).
READING_GRID = timedelta(minutes=15)
INTERPOLATION_MAX_MISSING = 7
# The widest distance between two neighbours that may still be bridged (2 h).
INTERPOLATION_SPAN = (INTERPOLATION_MAX_MISSING + 1) * READING_GRID
QUALITY_INTERPOLATED = "interpolated"
# Sometimes the gateway does not leave a lost quarter hour out but lists a
# placeholder for it: the previous reading once more, with the status "not
# present" (measured: same value and second :00 in all 11 cases of 18 months).
# It is treated like a missing reading everywhere (see measured_readings).
QUALITY_NOT_PRESENT = "not_present"
# Not usable as a neighbour either: a reading the gateway itself calls invalid.
_UNUSABLE_NEIGHBOUR = frozenset({"invalid", QUALITY_NOT_PRESENT})

# Consumer-log export (action=exportLogData). The gateway refuses a range with
# more entries than this and names the count instead of sending a file: "Die
# Abfrage liefert 1260 Datensätze zurück. Es sind nur 1000 erlaubt." (PPC
# handbook p. 51; reproduced on a real gateway 2026-10-01). The on-screen log
# view (action=log) has no such limit, only the export does.
LOG_EXPORT_MAX_ENTRIES = 1000
# Splitting aims below the limit: equal time slices hold equal numbers of
# entries only on average, and the log grows while the export runs (every
# login, including this one, writes an entry).
LOG_EXPORT_TARGET_ENTRIES = 900
# Ceiling for gateway requests in one log export. A year with a polling client
# logging in every 10 minutes holds ~50,000 entries, i.e. ~60 exports plus a
# few refused attempts; anything far beyond that is a runaway, not a log.
LOG_EXPORT_MAX_REQUESTS = 200

# Meter export (action=exportMeterValues). The gateway assembles the whole
# signed file before it sends its answer, so this one request may stay
# silent much longer than a page view. Only it gets the longer read limit; a
# hanging login, the navigation and the nightly fetch still fail after 30 s.
# The read limit is the longest SILENCE, not the total duration: the transfer
# that follows may take longer as long as data keeps arriving.
# Why 2 minutes (a judgement, not a measurement): every export of up to 111
# days finished within the old 30 s limit (exact times were never measured),
# and the one request that took long - a whole year, 2026-10-03 - was aborted
# by the gateway itself with HTTP 500 after 48 s. Waiting much longer than
# that gains nothing. Exports are split into parts of at most three months
# (services.split_export_range), so no request comes near a year.
CMS_EXPORT_READ_TIMEOUT_S = 120.0
CMS_EXPORT_TIMEOUT = httpx.Timeout(30.0, read=CMS_EXPORT_READ_TIMEOUT_S)

_LOG_COUNT_RE = re.compile(r"liefert\s+(\d+)\s+Datens", re.IGNORECASE)

# Where in the conversation with the gateway a request failed. The user-facing
# reasons below name the step; its words are the "step_<value>" entry of the
# "exceptions" block in the translations.
STEP_LOGIN = "login"
STEP_METER_PAGE = "meter_page"
STEP_QUERY_FORM = "query_form"
STEP_METER_VALUES = "meter_values"

_STEP_BY_ACTION = {
    "meterform": STEP_METER_PAGE,
    "showMeterValuesForm": STEP_QUERY_FORM,
    "showMeterValues": STEP_METER_VALUES,
}

# User-facing reasons a request to the gateway failed: keys of the
# "exceptions" block in the translations. The coordinator puts them into the
# fetch notices and onto the integration card, the technical English message
# goes along as the detail.
REASON_UNREACHABLE = "reason_unreachable"  # no connection at all
REASON_NO_ANSWER = "reason_no_answer"  # connected, but silent too long
REASON_CONNECTION_DROPPED = "reason_connection_dropped"
REASON_HTTP_ERROR = "reason_http_error"
REASON_REQUEST_FAILED = "reason_request_failed"  # any other transport error
REASON_NO_SESSION_KEY = "reason_no_session_key"
REASON_NO_METER_SELECT = "reason_no_meter_select"
REASON_NO_METER = "reason_no_meter"
REASON_NO_QUERY_ID = "reason_no_query_id"
REASON_NO_VALUES_TABLE = "reason_no_values_table"
REASON_NOT_LOGGED_IN = "reason_not_logged_in"

# How much of a gateway page a reason quotes. The longest message page seen on
# a real gateway, the self-test notice, has 208 characters; data pages are
# far longer and get cut. The full text goes to the debug log.
PAGE_QUOTE_LIMIT = 300


class SmgwClientError(Exception):
    """Base exception for SMGW client errors.

    The message is technical English, for the log. ``reason`` names the
    user-facing explanation (see the ``REASON_*`` keys) and ``placeholders``
    fill it; a ``step`` placeholder holds one of the ``STEP_*`` values.
    ``detail`` is the technical text shown below the explanation: the message,
    or a shorter one when the explanation already quotes the gateway page.
    Errors without a reason are explained by their message alone.
    """

    def __init__(
        self,
        message: str = "",
        *,
        reason: str | None = None,
        detail: str | None = None,
        **placeholders: str,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.detail = detail or message
        self.placeholders = placeholders


class SmgwAuthError(SmgwClientError):
    """Authentication error."""


class SmgwConnectionError(SmgwClientError):
    """Connection error."""


class SmgwTimeoutError(SmgwConnectionError):
    """The gateway accepted a request but sent no answer in time.

    Raised for a read timeout only: the gateway was reachable and silent, for
    an export typically still assembling the file. A timeout while connecting
    stays a plain :class:`SmgwConnectionError`.
    """


class SmgwServerError(SmgwClientError):
    """HTTP 4xx/5xx from the SMGW. On the CMS export endpoint this typically
    means the gateway has no data for the requested range (e.g. before the
    meter was commissioned). It is also how the gateway refused a whole year
    (HTTP 500 after 48 s, 2026-10-03), so the message carries the readable
    text of the answer to tell the two apart in the log."""


class SmgwNoDataError(SmgwClientError):
    """The SMGW responded normally but has no usable readings for the target day.

    Distinct from :class:`SmgwParseError` (broken/unexpected HTML): here the page
    parsed fine, the gateway just has no (complete) daily values for the requested
    date — e.g. a frozen meter after an account/meter swap, or a fresh install for
    a date the gateway never recorded. The coordinator turns this into a
    self-healing HA repair issue instead of an auth/connection failure."""


class SmgwDayNotClosedError(SmgwNoDataError):
    """The day's closing reading is missing and nothing follows it yet.

    Right after midnight the reading that would allow an interpolation may
    simply not exist yet. The coordinator asks again a little later instead of
    publishing a day without its end.
    """


class SmgwParseError(SmgwClientError):
    """HTML parsing error."""


class SmgwMeterMissingError(SmgwParseError):
    """The configured meter is not in the gateway's meter dropdown.

    Typically a replaced meter. Both sides go along in full, so the notice
    can name the old meter and the one now offered.
    """

    def __init__(self, configured: str, available: list[str]) -> None:
        super().__init__(
            f"Configured meter '{configured}' not found in SMGW dropdown "
            f"(available: {', '.join(available)})"
        )
        self.configured = configured
        self.available = available


class SmgwLogLimitError(SmgwClientError):
    """A log range could not be split into pieces the gateway will export.

    Raised when more than :data:`LOG_EXPORT_MAX_ENTRIES` entries share a
    single second, or when the export would need more than
    :data:`LOG_EXPORT_MAX_REQUESTS` gateway requests.
    """


@dataclass
class LogChunk:
    """One signed log export as delivered by the gateway."""

    from_dt: datetime  # naive local time, as sent in the request
    to_dt: datetime
    content: bytes


@dataclass
class LogExportResult:
    """Everything one (possibly split) log export brought back."""

    chunks: list[LogChunk]
    # Ranges the gateway refused as too large, with the entry count it named.
    # Their entries must all turn up in the chunks they were split into.
    refused: list[tuple[datetime, datetime, int]]
    requests: int


def classify_log_export(content: bytes) -> tuple[str, int | None]:
    """Tell what the gateway sent back for an ``exportLogData`` request.

    Returns ``("cms", None)`` for a signed export, ``("too_many", n)`` when
    the gateway refused the range for holding ``n`` entries, ``("empty",
    None)`` for a range without entries, and ``("unknown", None)`` otherwise.

    Decided by content, not by HTTP status: the refusal arrives as a bare text
    page whose status was never captured, and the meter-value export answers
    "no data" with an HTTP 500. The text is HTML-escaped once or twice
    ("Datens&auml;tze" was shown literally in the browser), so it is unescaped
    before matching. An empty range is answered with the bare text
    "Keine Daten" (observed on a real gateway 2026-10-01); the on-screen view
    says "Keine Daten vorhanden.", which the same check covers.
    """
    if not content.strip():
        return "empty", None
    if content[:1] == b"\x30" and b"<?xml" in content:  # DER SEQUENCE + payload
        return "cms", None
    text = html.unescape(html.unescape(content.decode("utf-8", "replace")))
    match = _LOG_COUNT_RE.search(text)
    if match:
        return "too_many", int(match.group(1))
    if "Keine Daten" in text:
        return "empty", None
    return "unknown", None


def _visible_text(content: bytes, limit: int = 200) -> str:
    """The readable text of a gateway answer, for the log.

    Tags are dropped before anything is logged, which also drops the session
    token: the gateway's pages carry it only as an attribute value
    (``<input name="tkn" value="...">``).
    """
    text = re.sub(r"<[^>]*>", " ", content.decode("utf-8", "replace"))
    text = " ".join(html.unescape(html.unescape(text)).split())
    return text if len(text) <= limit else text[:limit] + " …"


# The answer to a meter-value query for a range without values: no values
# table, only the sentence "Keine Zählerdaten vorhanden" (measured on firmware
# 00931-34864, 2026-11-29). The log view of the same gateway says "Keine Daten
# vorhanden." in that situation, so both wordings count.
_NO_METER_DATA_RE = re.compile(
    r"Keine\s+(?:Zähler)?daten\s+vorhanden", re.IGNORECASE
)

# Meter numbers and gateway ids (DIN 43863-5: energy type or "E", three
# letters for the manufacturer, ten digits). Either one is enough to pose as
# the customer, so neither reaches an error message in full.
_DEVICE_ID_RE = re.compile(r"\b([0-9A-Za-z][A-Za-z]{3})\d{10}\b")


def _mask_device_ids(text: str) -> str:
    """``text`` with meter numbers and gateway ids cut to 4 characters."""
    return _DEVICE_ID_RE.sub(lambda match: match.group(1) + "*" * 10, text)


def _says_no_meter_data(soup: BeautifulSoup) -> bool:
    """Does the page say that the queried range holds no meter values?"""
    return bool(_NO_METER_DATA_RE.search(html.unescape(soup.get_text(" "))))


def _page_message(soup: BeautifulSoup, limit: int = PAGE_QUOTE_LIMIT) -> str:
    """What a gateway page says, without its menu and forms, for a reason.

    Menu and query form are the same on every page and hold the meter number
    in the meter dropdown; without them, the headline and the gateway's own
    message remain. A longer text is cut for the notice and logged in full at
    debug level. Changes ``soup``.
    """
    content = soup.find("div", class_="content") or soup.body or soup
    for tag in content.find_all(["form", "script", "style"]):
        tag.decompose()
    text = " ".join(html.unescape(content.get_text(" ")).split())
    text = _mask_device_ids(text)
    if not text:
        return "—"
    if len(text) <= limit:
        return text
    _LOGGER.debug("Full text of the unexpected gateway page: %s", text)
    return text[:limit] + " …"


def _page_quote(page: str) -> str:
    """:func:`_page_message` for a page given as HTML text."""
    return _page_message(BeautifulSoup(page, "html.parser"))


def _timeout_seconds(err: httpx.TimeoutException) -> str:
    """The limit a timed-out request ran into, in whole seconds."""
    which = {
        httpx.ConnectTimeout: "connect",
        httpx.ReadTimeout: "read",
        httpx.WriteTimeout: "write",
        httpx.PoolTimeout: "pool",
    }.get(type(err), "read")
    try:
        seconds = err.request.extensions["timeout"][which]
    except (RuntimeError, KeyError, TypeError):
        seconds = None
    return f"{seconds:g}" if isinstance(seconds, (int, float)) else "30"


def _transport_error(
    err: httpx.RequestError, step: str, base_url: str
) -> SmgwConnectionError:
    """Sort a failed request by what it says about the gateway.

    No connection at all (cable, address, routing) has to be told apart from
    a gateway that was reached and then failed: the first is a matter of the
    network, the second one of the gateway. httpx reports a failed TLS
    handshake as ConnectError too, so it counts as no connection.
    """
    where = f"(step: {step})"
    if isinstance(err, (httpx.ConnectError, httpx.ConnectTimeout)):
        return SmgwConnectionError(
            f"No connection to the SMGW at {base_url} {where}: {err!r}",
            reason=REASON_UNREACHABLE,
            host=SmgwClient.parse_host_from_url(base_url),
        )
    if isinstance(err, httpx.TimeoutException):
        seconds = _timeout_seconds(err)
        return SmgwConnectionError(
            f"No answer from the SMGW within {seconds} s {where}: {err!r}",
            reason=REASON_NO_ANSWER,
            step=step,
            seconds=seconds,
        )
    if isinstance(
        err,
        (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError,
         httpx.CloseError),
    ):
        return SmgwConnectionError(
            f"The SMGW closed the connection without a complete answer "
            f"{where}: {err!r}",
            reason=REASON_CONNECTION_DROPPED,
            step=step,
        )
    return SmgwConnectionError(
        f"Request to the SMGW failed {where}: {err!r}",
        reason=REASON_REQUEST_FAILED,
        step=step,
    )


def _http_error(status: int, step: str) -> SmgwConnectionError:
    """An error status from the gateway, always with its code."""
    phrase = httpx.codes.get_reason_phrase(status)
    return SmgwConnectionError(
        f"HTTP error {status} ({phrase or 'no standard name'}) "
        f"(step: {step})",
        reason=REASON_HTTP_ERROR,
        step=step,
        status=str(status),
        status_text=phrase or "—",
    )


def _step_of(data: dict) -> str:
    """The step a POST belongs to; actions without own words keep their name."""
    action = str(data.get("action"))
    return _STEP_BY_ACTION.get(action, action)


def _not_logged_in() -> SmgwClientError:
    """A request about to go out without a session: a bug in this code."""
    return SmgwClientError(
        "Not logged in - no CSRF token available", reason=REASON_NOT_LOGGED_IN
    )


@dataclass
class _LogExportState:
    chunks: list[LogChunk] = field(default_factory=list)
    refused: list[tuple[datetime, datetime, int]] = field(default_factory=list)
    requests: int = 0
    relogins_left: int = 1


@dataclass
class MeterReading:
    """A single meter reading from the SMGW."""

    timestamp: datetime
    obis_code: str
    value: float
    unit: str
    quality: str


@dataclass
class InterpolatedReading(MeterReading):
    """A missing reading, calculated from the two readings around the gap."""

    before: MeterReading
    after: MeterReading

    @property
    def max_deviation(self) -> float:
        """How far the true reading can be away at most, in kWh.

        The register never runs backwards, so the true reading lies between
        the two neighbours.
        """
        return round(
            max(self.value - self.before.value, self.after.value - self.value), 4
        )


@dataclass(frozen=True)
class MissingReading:
    """A boundary reading the gateway lacks and that cannot be interpolated.

    ``first`` and ``last`` are the first and last quarter hour of the gap;
    ``None`` where the readings at hand do not show its end.
    """

    obis_code: str
    timestamp: datetime
    first: datetime | None
    last: datetime | None

    @property
    def in_repeated_hour(self) -> bool:
        """Whether it falls into the hour the autumn clock change repeats."""
        return _is_repeated(self.timestamp)


@dataclass
class SmgwDeviceInfo:
    """Device information parsed from the SMGW."""

    meter_id: str  # e.g. "1lgz0072999211" (the selected or first one)
    firmware_version: str  # e.g. "00861-34788"
    available_meter_ids: list[str] = field(default_factory=list)
    """All meter IDs visible in the SMGW's meter dropdown.

    Single-meter SMGWs return a list of length 1; multi-meter SMGWs
    (e.g. Modul-2 installations with separate import and PV-production
    meters) return >=2. Used by the config flow to decide whether a
    meter-selection step is needed.
    """


# Parsed tariff-zone definition: ordered (segment start time, zone name)
# pairs, the first entry starting at 00:00. A zone name may appear in several
# segments (e.g. Octopus Heat's "Standard" zone covers three windows a day);
# such segments are summed into one zone total.
TariffZones = list[tuple[time, str]]


@dataclass
class DailyData:
    """Processed daily meter data.

    ``import_boundaries`` holds the absolute 1.8.0 readings at every segment
    boundary in config order: index 0 is midnight of the target day (reading
    A), the last index is midnight of the following day (reading C), and the
    entries between are the configured switch times. ``zone_totals`` maps each
    distinct zone name (in order of first appearance) to the summed kWh of its
    segments.

    The three feed-in (2.8.0) values are ``None`` when the meter does record
    feed-in but a reading the value depends on is missing: that day's
    feed-in is unknown, not zero. A meter without any 2.8.0 reading has
    0.0 throughout. The import values follow the same rule: a boundary that
    is missing and cannot be interpolated is ``None``, and so is every value
    that depends on it.

    ``interpolated_import`` (index into ``import_boundaries``) and
    ``interpolated_export`` (0 = opening, 1 = closing midnight) name the
    boundaries that were interpolated, ``interpolated_zones`` the readings each
    zone total owes to that. ``missing`` lists the boundaries left without a
    value.
    """

    date: date
    import_boundaries: list[float | None]
    export_midnight: float | None
    export_next_midnight: float | None
    zone_totals: dict[str, float | None]
    daily_import_total: float | None
    daily_export_total: float | None
    raw_readings: list[MeterReading] = field(default_factory=list)
    interpolated_import: dict[int, InterpolatedReading] = field(
        default_factory=dict
    )
    interpolated_export: dict[int, InterpolatedReading] = field(
        default_factory=dict
    )
    interpolated_zones: dict[str, list[InterpolatedReading]] = field(
        default_factory=dict
    )
    missing: list[MissingReading] = field(default_factory=list)

    @property
    def interpolated(self) -> list[InterpolatedReading]:
        """Every interpolated reading of the day, import first."""
        return [
            *(r for _i, r in sorted(self.interpolated_import.items())),
            *(r for _i, r in sorted(self.interpolated_export.items())),
        ]


def measured_readings(
    meter_readings: list[MeterReading], obis_code: str | None = None
) -> list[MeterReading]:
    """The readings (of one register) without the gateway's placeholders."""
    return [
        r
        for r in meter_readings
        if r.quality != QUALITY_NOT_PRESENT
        and (obis_code is None or r.obis_code == obis_code)
    ]


def find_closest_reading(
    meter_readings: list[MeterReading],
    target_dt: datetime,
    tolerance_minutes: int = 7,
) -> MeterReading | None:
    """Find the reading closest to ``target_dt`` within a tolerance window.

    Matches the SMGW's 15-minute reading grid (default +/- 7 minutes).
    Returns ``None`` if no reading falls inside the window. Shared by the
    strict daily processing and the tolerant range aggregation.
    """
    best: MeterReading | None = None
    best_delta = timedelta.max
    for r in meter_readings:
        delta = abs(r.timestamp - target_dt)
        if delta <= timedelta(minutes=tolerance_minutes) and delta < best_delta:
            best = r
            best_delta = delta
    return best


def find_closest_value(
    meter_readings: list[MeterReading],
    target_dt: datetime,
    tolerance_minutes: int = 7,
) -> float | None:
    """Value of the reading closest to ``target_dt`` (see find_closest_reading)."""
    reading = find_closest_reading(meter_readings, target_dt, tolerance_minutes)
    return reading.value if reading else None


# German legal time (MEZ/MESZ). Reading timestamps are naive wall-clock times
# in it, and tariff switch times describe a normalized day in it (BDEW UTILTS
# AHB "Definitionen"), so the two DST days need an explicit rule.
_LEGAL_TZ = ZoneInfo("Europe/Berlin")


def _is_nonexistent(local: datetime) -> bool:
    """True if the naive wall-clock time was skipped by the spring change."""
    aware = local.replace(tzinfo=_LEGAL_TZ)
    return aware.astimezone(UTC).astimezone(_LEGAL_TZ).replace(tzinfo=None) != local


def _first_existing(local: datetime) -> datetime:
    """``local`` itself, or the first grid time after the spring gap."""
    probe = local
    for _ in range(8):  # the German gap is one hour, i.e. four grid steps
        if not _is_nonexistent(probe):
            break
        probe += READING_GRID
    return probe


def _local_now() -> datetime:
    """The current wall-clock time in German legal time (naive)."""
    return datetime.now(_LEGAL_TZ).replace(tzinfo=None)


def _is_repeated(local: datetime) -> bool:
    """True if the naive wall-clock time occurs twice (autumn change)."""
    aware = local.replace(tzinfo=_LEGAL_TZ)
    return aware.replace(fold=0).utcoffset() != aware.replace(fold=1).utcoffset()


def utc_instant(local: datetime) -> datetime:
    """The real moment of a naive legal-time timestamp, as aware UTC.

    In the repeated autumn hour both passes share one naive wall-clock time
    and differ only in ``fold`` (the CMS parser sets ``fold=1`` on the second
    pass). Naive datetimes compare and hash equal regardless of ``fold``, so
    anything that sorts or groups readings across that hour must use this
    instead. HTML-table readings carry no ``fold`` and are never grouped this
    way (the nightly fetch resolves boundaries with find_boundary_reading).
    """
    return local.replace(tzinfo=_LEGAL_TZ).astimezone(UTC)


def _clear_of_dst_change(
    points: list[datetime], from_dt: datetime, to_dt: datetime
) -> list[datetime]:
    """Move log-export split points out of the hour a DST change touches.

    The gateway reads ``from``/``to`` as local wall-clock time. On the two
    change days 02:00-02:59 does not exist (spring) or exists twice
    (autumn), and how PPC resolves such a string is unknown: a refusal
    ("Ungültige Zeitangabe") would abort the export, two different passes on
    either side of a split would leave a gap. A computed split point in that
    hour therefore moves to 03:00, which exists exactly once on both days
    (German legal time changes at 02:00/03:00). Which days are affected comes
    from the tz database, so future and past changes need no list here.
    Points pushed out of (from_dt, to_dt) or onto each other are dropped;
    the user's own from/to are never moved. An empty result means the caller
    keeps the original points (a range lying entirely inside that hour).
    """
    moved: list[datetime] = []
    for point in points:
        if _is_nonexistent(point) or _is_repeated(point):
            point = point.replace(hour=3, minute=0, second=0, microsecond=0)
        if from_dt < point < to_dt and point not in moved:
            moved.append(point)
    return sorted(moved)


def find_boundary_reading(
    meter_readings: list[MeterReading],
    target_dt: datetime,
    tolerance_minutes: int = 7,
) -> MeterReading | None:
    """Resolve a tariff boundary given as a wall-clock time in legal time.

    Identical to :func:`find_closest_reading` on every ordinary day. On the
    two DST days a boundary inside 02:00-03:00 needs a rule:

    - Spring (clocks jump from 02:00 to 03:00): the boundary's wall-clock time
      never occurs, so there is no reading for it. It takes effect at the
      jump, i.e. at the first wall-clock time after the gap (03:00).
    - Autumn (clocks go back from 03:00 to 02:00): the wall-clock time occurs
      twice and two readings share the same naive timestamp. The first pass
      wins ("2A" in PTB terms) - the first moment the clock shows that time.
      The import register is cumulative, so the lower value is the earlier
      reading; this holds whatever order the HTML table or the CMS export
      lists the rows in. Both list both passes: the CMS by its UTC times,
      the HTML table newest first (checked on a real gateway for
      2025-10-26, 2026-10-02).
    - Autumn with only ONE reading near the repeated time: it cannot be told
      which pass it belongs to, and picking the wrong one moves an hour of
      consumption into another zone (6.8 kWh on 2025-10-26). The boundary
      counts as missing instead, so the nightly fetch rejects the day and
      the export leaves the affected zones empty - never a guessed value.
      Complete data always has both passes, so this needs a gap in the data.
    """
    probe = _first_existing(target_dt)
    if probe != target_dt:
        return find_closest_reading(meter_readings, probe, tolerance_minutes)

    if not _is_repeated(target_dt):
        return find_closest_reading(meter_readings, target_dt, tolerance_minutes)

    window = timedelta(minutes=tolerance_minutes)
    candidates = [
        r for r in meter_readings if abs(r.timestamp - target_dt) <= window
    ]
    if not candidates:
        return None
    if len(candidates) == 1:
        _LOGGER.warning(
            "Only one reading near %s, which occurs twice on the DST change "
            "day; it cannot be told which pass it belongs to, so the boundary "
            "is treated as missing",
            target_dt,
        )
        return None
    return min(candidates, key=lambda r: r.value)


def interpolate_reading(
    meter_readings: list[MeterReading], target_dt: datetime
) -> InterpolatedReading | None:
    """Calculate a missing reading from the readings around the gap.

    Linear in time between the last reading before and the first one after
    ``target_dt``. ``meter_readings`` must hold a single register. Returns
    ``None`` if there is no neighbour on one side, if more than
    :data:`INTERPOLATION_MAX_MISSING` readings are missing in a row, or if the
    register runs backwards across the gap (meter swap).

    The repeated autumn hour stays out of it, as a target and as a neighbour:
    a reading from the HTML table does not tell which pass it belongs to (see
    :func:`find_boundary_reading`), so its real moment is unknown.
    """
    target_dt = _first_existing(target_dt)
    if _is_repeated(target_dt):
        return None
    target = utc_instant(target_dt)
    # An hour on top of the span covers the clock change; the exact check
    # below works on real time.
    reach = INTERPOLATION_SPAN + timedelta(hours=1)
    before: tuple[datetime, MeterReading] | None = None
    after: tuple[datetime, MeterReading] | None = None
    for reading in meter_readings:
        if (
            abs(reading.timestamp - target_dt) > reach
            or reading.quality in _UNUSABLE_NEIGHBOUR
            or _is_repeated(reading.timestamp)
        ):
            continue
        moment = utc_instant(reading.timestamp)
        if moment <= target:
            if before is None or moment > before[0]:
                before = (moment, reading)
        elif after is None or moment < after[0]:
            after = (moment, reading)
    if before is None or after is None:
        return None
    if round((after[0] - before[0]) / READING_GRID) - 1 > INTERPOLATION_MAX_MISSING:
        return None
    rise = after[1].value - before[1].value
    if rise <= -NEGATIVE_TOLERANCE_KWH:
        return None
    share = (target - before[0]) / (after[0] - before[0])
    return InterpolatedReading(
        timestamp=target_dt,
        obis_code=before[1].obis_code,
        value=round(before[1].value + max(rise, 0.0) * share, 4),
        unit=before[1].unit,
        quality=QUALITY_INTERPOLATED,
        before=before[1],
        after=after[1],
    )


def missing_reading(
    meter_readings: list[MeterReading], obis_code: str, target_dt: datetime
) -> MissingReading:
    """Describe the gap around a boundary that has no value.

    ``meter_readings`` must hold a single register. In the repeated autumn
    hour the boundary stands for itself: its neighbours are there, only the
    pass they belong to is unknown.
    """
    if _is_repeated(target_dt):
        return MissingReading(obis_code, target_dt, target_dt, target_dt)
    known = [
        r.timestamp for r in meter_readings if r.quality not in _UNUSABLE_NEIGHBOUR
    ]
    before = max((ts for ts in known if ts < target_dt), default=None)
    after = min((ts for ts in known if ts > target_dt), default=None)
    return MissingReading(
        obis_code,
        target_dt,
        before + READING_GRID if before is not None else None,
        after - READING_GRID if after is not None else None,
    )


def resolve_boundary(
    meter_readings: list[MeterReading], target_dt: datetime
) -> MeterReading | None:
    """The reading at a boundary: measured, else interpolated, else ``None``.

    ``meter_readings`` must hold a single register. Shared by the nightly
    fetch and the export, so both show the same value for a gap. A placeholder
    counts as a gap: its value is a quarter hour (or more) too old.
    """
    measured = measured_readings(meter_readings)
    reading = find_boundary_reading(measured, target_dt)
    if reading is not None:
        return reading
    return interpolate_reading(measured, target_dt)


def midnight_neighbour_ranges(
    meter_readings: list[MeterReading], start: datetime, end: datetime
) -> list[tuple[datetime, datetime]]:
    """What else to ask for so that a missing midnight can be interpolated.

    ``meter_readings`` is what the gateway returned for ``start`` .. ``end``.
    A range from midnight to midnight holds the neighbours of its first and of
    its last midnight on one side only. The result covers the other side, for
    as many hours as may be bridged, and only where it can help: an ordinary
    range needs nothing. Shared by the nightly fetch and the export.
    """
    opening = datetime.combine(start.date(), time(0, 0, 1))
    if opening < start:
        opening += timedelta(days=1)
    closing = datetime.combine(end.date(), time(0, 0, 1))
    if closing > end:
        closing -= timedelta(days=1)

    ranges: list[tuple[datetime, datetime]] = []
    for boundary, sign in ((opening, 1), (closing, -1)):
        if not start <= boundary <= end:
            continue
        if sign > 0:
            first, last = boundary.replace(second=0) - INTERPOLATION_SPAN, start
        else:
            # 01:59:59, because 02:00 does not exist on the spring change
            # day; the last useful neighbour is at 01:45. The gateway refuses
            # a range that ends in the future.
            first, last = end, min(
                _local_now().replace(microsecond=0),
                boundary + INTERPOLATION_SPAN - timedelta(seconds=2),
            )
        if first >= last:
            continue
        near = [
            r
            for r in meter_readings
            if abs(r.timestamp - boundary) < INTERPOLATION_SPAN
        ]
        for obis in (OBIS_IMPORT, OBIS_EXPORT):
            own = measured_readings(near, obis)
            if resolve_boundary(own, boundary) is None and any(
                sign * (r.timestamp - boundary) > timedelta(0) for r in own
            ):
                ranges.append((first, last))
                break
    return ranges


class SmgwClient:
    """Client for PPC SMGW HAN interface."""

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        lock: asyncio.Lock | None = None,
    ) -> None:
        """Initialize the SMGW client."""
        self._base_url = base_url.rstrip("/")
        self._username = username
        self._password = password
        self._token: str | None = None
        self._client: httpx.AsyncClient | None = None
        # Firmware from the footer of the last login page (None before the
        # first login or if the footer had none).
        self._firmware: str | None = None
        # Gateway id from the signature of the last signed answer (None until
        # one arrived; see gateway_id.py for why no page can tell it).
        self._gateway_id: str | None = None
        # Serializes all SMGW sessions. The SMGW allows only one active
        # session per account, so the nightly daily fetch, user-triggered
        # exports and config-flow validation must not run concurrently —
        # ACROSS config entries too. HA callers therefore inject the shared
        # per-gateway lock (see ``gateway_lock`` in ``__init__.py``); a
        # private lock is only the fallback for standalone use (tests).
        self._lock = lock or asyncio.Lock()

    async def _get_client(self) -> httpx.AsyncClient:
        """Get or create the httpx client."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                verify=False,  # SMGW uses self-signed certificates
                timeout=30.0,
                follow_redirects=True,
            )
        return self._client

    async def close(self) -> None:
        """Close the HTTP client."""
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def _login(self) -> str:
        """Log in to the SMGW and obtain session cookie + CSRF token.

        Returns the login page HTML for further parsing (e.g. firmware).
        All httpx exceptions are wrapped into SmgwClientError subtypes.
        """
        client = await self._get_client()
        try:
            response = await client.get(
                self._base_url,
                auth=httpx.DigestAuth(self._username, self._password),
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as err:
            if err.response.status_code in (401, 403):
                raise SmgwAuthError(
                    f"Authentication failed: {err.response.status_code}"
                ) from err
            raise _http_error(err.response.status_code, STEP_LOGIN) from err
        except httpx.RequestError as err:
            raise _transport_error(err, STEP_LOGIN, self._base_url) from err

        self._token = self._parse_token(response.text)
        if not self._token:
            # Every page of the gateway carries the session key (tkn), even
            # the self-test notice; a page without one is not the start page.
            detail = "Could not extract the CSRF token (tkn) from the login page"
            page = _page_quote(response.text)
            raise SmgwParseError(
                f"{detail}: {page!r}",
                reason=REASON_NO_SESSION_KEY,
                detail=detail,
                page=page,
            )

        firmware = self._parse_firmware(response.text)
        if firmware != "unknown":
            self._firmware = firmware

        _LOGGER.debug("SMGW login successful, token obtained")
        return response.text

    @property
    def firmware_version(self) -> str | None:
        """Firmware the gateway reported at the last login, if any."""
        return self._firmware

    @property
    def gateway_id(self) -> str | None:
        """Id of the gateway that signed the last signed answer, if any."""
        return self._gateway_id

    def _remember_gateway_id(self, content: bytes) -> None:
        if gateway_id := gateway_id_from_cms(content):
            self._gateway_id = gateway_id

    async def _post(self, data: dict) -> str:
        """Send a POST request with the current session.

        All httpx exceptions are wrapped into SmgwClientError subtypes.
        """
        if not self._token:
            raise _not_logged_in()

        client = await self._get_client()
        post_data = {"tkn": self._token, **data}
        step = _step_of(data)

        try:
            response = await client.post(
                self._base_url,
                data=post_data,
                auth=httpx.DigestAuth(self._username, self._password),
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as err:
            raise _http_error(err.response.status_code, step) from err
        except httpx.RequestError as err:
            raise _transport_error(err, step, self._base_url) from err

        new_token = self._parse_token(response.text)
        if new_token:
            self._token = new_token

        return response.text

    async def _post_binary(
        self, data: dict, *, timeout: httpx.Timeout | None = None
    ) -> tuple[bytes, str | None]:
        """Send a POST and return the raw body + suggested filename.

        Like :meth:`_post` but for binary downloads (the signed CMS export):
        returns the response bytes instead of decoded text and does not try to
        parse a CSRF token from the body. All httpx exceptions are wrapped into
        SmgwClientError subtypes. ``timeout`` replaces the client's 30 s for
        this one request.
        """
        response = await self._send(data, timeout=timeout)
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as err:
            # The CMS export endpoint answers with an HTTP error for a range it
            # has no data for (e.g. before the meter was commissioned); surface
            # that distinctly so the coordinator can map it to a clean "no data".
            # The gateway's own words go along: the year it refused on
            # 2026-10-03 answered HTTP 500 too, and its text was never seen.
            raise SmgwServerError(
                f"HTTP error: {err.response.status_code}: "
                f"{_visible_text(response.content)!r}"
            ) from err

        filename = self._parse_content_disposition_filename(
            response.headers.get("content-disposition")
        )
        return response.content, filename

    async def _send(
        self, data: dict, *, timeout: httpx.Timeout | None = None
    ) -> httpx.Response:
        """POST with the current session and return the response unchecked.

        Transport errors are wrapped into SmgwClientError subtypes; the HTTP
        status is left to the caller. The log export needs the body of an
        error answer too, because the gateway names the entry count there.
        ``timeout`` replaces the client's 30 s for this one request.

        The time until the response headers and the transfer of the body
        after them are logged at INFO: for the meter export they are the only
        way to learn how long the gateway really needs, which the export
        timeout is a guess about. Headers are not the first byte of the file:
        a nine-month export once ran into the read limit while still waiting
        for them, so the gateway seems to send them only once the file is
        assembled, but that is not proven.
        """
        if not self._token:
            raise _not_logged_in()

        step = _step_of(data)
        client = await self._get_client()
        request = client.build_request(
            "POST",
            self._base_url,
            data={"tkn": self._token, **data},
            timeout=timeout or client.timeout,
        )
        started = monotonic()
        try:
            # Streamed only to tell the gateway's preparation time from the
            # transfer; the body is read completely right here.
            response = await client.send(
                request,
                auth=httpx.DigestAuth(self._username, self._password),
                stream=True,
            )
            headers_after = monotonic() - started
            try:
                await response.aread()
            finally:
                await response.aclose()
        except httpx.ReadTimeout as err:
            raise SmgwTimeoutError(
                f"No answer within {monotonic() - started:.0f} s: {err!r}",
                reason=REASON_NO_ANSWER,
                step=step,
                seconds=_timeout_seconds(err),
            ) from err
        except httpx.RequestError as err:
            raise _transport_error(err, step, self._base_url) from err
        _LOGGER.info(
            "SMGW %s: response headers after %.1f s, body of %d bytes in a "
            "further %.1f s (HTTP %s)",
            data.get("action"), headers_after, len(response.content),
            monotonic() - started - headers_after, response.status_code,
        )
        return response

    @staticmethod
    def _parse_content_disposition_filename(
        header: str | None,
    ) -> str | None:
        """Extract a filename from a Content-Disposition header, if any."""
        if not header:
            return None
        # RFC 5987 form first: filename*=UTF-8''percent%20encoded
        match = re.search(
            r"filename\*=(?:UTF-8'')?([^;]+)", header, re.IGNORECASE
        )
        if match:
            return urllib.parse.unquote(match.group(1).strip().strip('"'))
        match = re.search(r'filename="?([^";]+)"?', header, re.IGNORECASE)
        if match:
            return match.group(1).strip()
        return None

    async def _logout(self) -> None:
        """Log out from the SMGW."""
        try:
            await self._post({"action": "logout"})
            _LOGGER.debug("SMGW logout successful")
        except SmgwClientError:
            _LOGGER.debug("Logout failed (non-critical)")
        finally:
            await self.close()
            self._token = None

    def _parse_token(self, html: str) -> str | None:
        """Extract CSRF token from HTML hidden input field.

        Improved regex fallback to handle any attribute order.
        """
        soup = BeautifulSoup(html, "html.parser")
        token_input = soup.find("input", {"name": "tkn"})
        if token_input and token_input.get("value"):
            return token_input["value"]
        # Fallback regex: match name=tkn and value= in any order
        match = re.search(
            r'<input[^>]*name=["\']tkn["\'][^>]*value=["\']([^"\']+)["\']',
            html,
        )
        if match:
            return match.group(1)
        # Try reversed order (value before name)
        match = re.search(
            r'<input[^>]*value=["\']([^"\']+)["\'][^>]*name=["\']tkn["\']',
            html,
        )
        return match.group(1) if match else None

    @staticmethod
    def _parse_firmware(html: str) -> str:
        """Extract firmware version from the footer."""
        soup = BeautifulSoup(html, "html.parser")
        fw_div = soup.find("p", id="div_fwversion")
        if fw_div:
            return fw_div.get_text(strip=True)
        return "unknown"

    @staticmethod
    def parse_host_from_url(url: str) -> str:
        """Safely extract host from URL."""
        try:
            parsed = urllib.parse.urlparse(url)
            return parsed.hostname or "unknown"
        except Exception:
            return "unknown"

    @staticmethod
    def _extract_meter_id(option_text: str) -> str:
        """Extract the physical meter ID from a dropdown option text.

        Example: "01005e318002.1lgz0072999211.sm" -> "1lgz0072999211"
        """
        return option_text.removesuffix(".sm").rsplit(".", 1)[-1]

    async def _list_meter_options(self) -> list[tuple[str, str]]:
        """Fetch the meterform page and return all dropdown options.

        Returns a list of (mid, meter_id) tuples in the order they appear in
        the SMGW's meter dropdown. The list is guaranteed non-empty; the
        caller does not need to handle the empty case (a SmgwParseError is
        raised first).
        """
        html = await self._post({"action": "meterform"})
        soup = BeautifulSoup(html, "html.parser")

        select = soup.find("select", id="meterform_select_meter")
        if not select:
            select = soup.find("select", {"name": "mid"})
        if not select:
            detail = "Could not find the meter dropdown on the meter page"
            page = _page_message(soup)
            raise SmgwParseError(
                f"{detail}: {page!r}",
                reason=REASON_NO_METER_SELECT,
                detail=detail,
                page=page,
            )

        options: list[tuple[str, str]] = []
        for opt in select.find_all("option"):
            mid = opt.get("value")
            if not mid:
                continue
            text = opt.get_text(strip=True)
            meter_id = self._extract_meter_id(text)
            if not meter_id:
                _LOGGER.debug(
                    "Skipping dropdown option with unparseable text: %r", text
                )
                continue
            options.append((mid, meter_id))

        if not options:
            raise SmgwParseError(
                "No meter found in meter dropdown", reason=REASON_NO_METER
            )

        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "Meter dropdown contains %d option(s)", len(options)
            )
            for idx, (mid, meter_id) in enumerate(options):
                _LOGGER.debug(
                    "  option[%d]: mid=%r, meter_id=%r", idx, mid, meter_id
                )

        return options

    async def _navigate_to_meter(
        self, target_meter_id: str | None = None
    ) -> tuple[str, str]:
        """Navigate to the meter page and return (mid, meter_id).

        If ``target_meter_id`` is given, returns the matching option from the
        dropdown. If ``None`` (default), returns the first option — preserving
        legacy behaviour for callers that have not yet been updated.
        """
        options = await self._list_meter_options()

        if target_meter_id is None:
            mid, meter_id = options[0]
            _LOGGER.debug(
                "Using first meter (no target specified): mid=%s, meter_id=%s",
                mid, meter_id,
            )
            return mid, meter_id

        for mid, meter_id in options:
            if meter_id == target_meter_id:
                _LOGGER.debug(
                    "Selected configured meter: mid=%s, meter_id=%s",
                    mid, meter_id,
                )
                return mid, meter_id

        raise SmgwMeterMissingError(target_meter_id, [m for _, m in options])

    async def _get_meter_values_mid(self, mid: str) -> str:
        """Get the session mid needed for showMeterValues requests.

        The mid from the meter dropdown is not directly usable for data
        requests — a fresh mid is issued by the showMeterValuesForm page.
        """
        html = await self._post({"action": "showMeterValuesForm", "mid": mid})
        soup = BeautifulSoup(html, "html.parser")

        # Prefer the mid inside the data form specifically
        form = soup.find("form", {"name": "input_metervalues"})
        if form:
            mid_input = form.find("input", {"name": "mid", "type": "hidden"})
        else:
            mid_input = soup.find("input", {"name": "mid", "type": "hidden"})

        if not mid_input or not mid_input.get("value"):
            # mid: the hidden field with the gateway's handle for the meter in
            # this query (32 hex digits, new on every page), not the meter
            # number.
            detail = "Could not find the hidden field mid in showMeterValuesForm"
            page = _page_message(soup)
            raise SmgwParseError(
                f"{detail}: {page!r}",
                reason=REASON_NO_QUERY_ID,
                detail=detail,
                page=page,
            )

        values_mid = mid_input["value"]
        _LOGGER.debug("Got meter values mid=%s", values_mid)
        return values_mid

    def _parse_meter_values_table(self, html: str) -> list[MeterReading]:
        """Parse the Zählerstand HTML table into MeterReading objects.

        Rows come in pairs: line1 (import, with timestamp) followed by
        line2 (export, timestamp cell empty — inherits line1 timestamp).
        Values are plain text in <td> cells, not in <input> buttons.
        Data is in descending chronological order.
        """
        soup = BeautifulSoup(html, "html.parser")
        readings: list[MeterReading] = []

        table = soup.find("table", id="metervalue")
        if not table:
            if _says_no_meter_data(soup):
                # A range without values: the gateway sends no table at all,
                # only "Keine Zählerdaten vorhanden" (measured 2026-11-29).
                # The empty list lets _fetch_daily_data_locked raise
                # SmgwNoDataError, the same as an empty table below.
                _LOGGER.debug("The gateway has no meter values for this range")
                return readings
            # Any other page without the table is unexpected. Its own words
            # go into the error, so that a report shows what the gateway said.
            detail = "Meter values table not found in SMGW response"
            page = _page_message(soup)
            raise SmgwParseError(
                f"{detail}: {page!r}",
                reason=REASON_NO_VALUES_TABLE,
                detail=detail,
                page=page,
            )

        rows = table.find_all(
            "tr", id=lambda x: x and x.startswith("table_metervalues_line")
        )
        if not rows:
            # Table present but empty: no readings for this day either (for an
            # empty range, firmware 00931-34864 sends no table at all, above).
            # An empty list lets _fetch_daily_data_locked raise SmgwNoDataError.
            _LOGGER.warning("No meter value rows found in table")
            return readings

        last_timestamp: datetime | None = None
        last_quality = "valid"

        for row in rows:
            ts_td = row.find("td", id="table_metervalues_col_timestamp")
            value_td = row.find("td", id="table_metervalues_col_wert")
            unit_td = row.find("td", id="table_metervalues_col_einheit")
            obis_td = row.find("td", id="table_metervalues_col_obis")
            valid_td = row.find("td", id="table_metervalues_col_istvalide")

            # Update running timestamp when a new one appears (line1 rows only)
            if ts_td:
                ts_str = ts_td.get_text(strip=True)
                if ts_str:
                    # A non-empty but unparseable timestamp must invalidate
                    # the running timestamp — otherwise this row's value (and
                    # its paired export line) would silently be attributed to
                    # the PREVIOUS timestamp. Reset first, so the whole broken
                    # group is skipped instead of mis-dated.
                    last_timestamp = None
                    try:
                        last_timestamp = datetime.strptime(
                            ts_str, "%Y-%m-%d %H:%M:%S"
                        )
                    except ValueError:
                        _LOGGER.debug("Cannot parse timestamp: %s", ts_str)

            # The SMGW "ist valide" flag (1/2/3) is the gateway's own validity
            # status. It appears on the line1 row of each timestamp pair; the
            # line2 (export) row inherits it, mirroring the timestamp handling.
            # The textual "Status" cell holds the same info but has no stable
            # HTML id, so the id-addressable flag is parsed instead.
            if valid_td:
                valid_str = valid_td.get_text(strip=True)
                if valid_str:
                    # SMGW "ist valide" codes: 1=valid, 2=invalid, 3=not present.
                    last_quality = {
                        "1": "valid",
                        "2": "invalid",
                        "3": "not_present",
                    }.get(valid_str, valid_str)

            if not all([value_td, obis_td, last_timestamp]):
                continue

            obis_str = obis_td.get_text(strip=True)
            if obis_str not in (OBIS_IMPORT, OBIS_EXPORT):
                continue

            value_str = value_td.get_text(strip=True)
            unit_str = unit_td.get_text(strip=True) if unit_td else "kWh"

            try:
                readings.append(
                    MeterReading(
                        timestamp=last_timestamp,
                        obis_code=obis_str,
                        value=float(value_str),
                        unit=unit_str,
                        quality=last_quality,
                    )
                )
            except (ValueError, TypeError) as err:
                _LOGGER.debug("Skipping unparseable row: %s", err)

        _LOGGER.debug(
            "Parsed %d meter readings from Zählerstand data", len(readings)
        )
        return readings

    async def async_validate_and_get_device_info(
        self, target_meter_id: str | None = None
    ) -> SmgwDeviceInfo:
        """Validate connection and return device info.

        The returned :class:`SmgwDeviceInfo` always carries the full list of
        meter IDs visible in the SMGW's dropdown (``available_meter_ids``).
        The ``meter_id`` field is set to ``target_meter_id`` if given and
        found in the dropdown; otherwise to the first option (legacy
        behaviour for callers that have not yet been updated).
        """
        async with self._lock:
            return await self._validate_and_get_device_info_locked(
                target_meter_id
            )

    async def _validate_and_get_device_info_locked(
        self, target_meter_id: str | None
    ) -> SmgwDeviceInfo:
        """Body of :meth:`async_validate_and_get_device_info`, under lock."""
        try:
            login_html = await self._login()
            firmware = self._parse_firmware(login_html)

            options = await self._list_meter_options()
            available = [meter_id for _mid, meter_id in options]

            if target_meter_id is not None:
                if target_meter_id not in available:
                    raise SmgwMeterMissingError(target_meter_id, available)
                selected = target_meter_id
            else:
                selected = available[0]

            _LOGGER.info(
                "SMGW validated: meter_id=%s, firmware=%s, available=%s",
                selected,
                firmware,
                available,
            )

            return SmgwDeviceInfo(
                meter_id=selected,
                firmware_version=firmware,
                available_meter_ids=available,
            )
        finally:
            await self._logout()

    async def async_fetch_daily_data(
        self,
        target_date: date,
        zones: TariffZones,
        target_meter_id: str | None = None,
        known_registers: frozenset[str] = frozenset(),
    ) -> DailyData:
        """Fetch and process daily data for a given date.

        ``zones`` is the parsed tariff-zone definition (see :data:`TariffZones`).
        If ``target_meter_id`` is given, that specific meter from the SMGW
        dropdown is queried; otherwise the first option is used (legacy
        behaviour for single-meter SMGWs). ``known_registers`` names the
        registers (OBIS codes) this meter has delivered before, see
        :meth:`_process_readings`.
        """
        async with self._lock:
            return await self._fetch_daily_data_locked(
                target_date, zones, target_meter_id, known_registers
            )

    async def _fetch_daily_data_locked(
        self,
        target_date: date,
        zones: TariffZones,
        target_meter_id: str | None,
        known_registers: frozenset[str] = frozenset(),
    ) -> DailyData:
        """Body of :meth:`async_fetch_daily_data`, run under ``self._lock``."""
        try:
            await self._login()

            mid_dropdown, _meter_id = await self._navigate_to_meter(
                target_meter_id
            )
            mid = await self._get_meter_values_mid(mid_dropdown)

            # The range includes 00:15:00 of the next day to safely capture
            # the 00:00:01 closing reading within the 7-minute tolerance
            # window.
            start = datetime.combine(target_date, time(0, 0))
            end = start + timedelta(days=1, minutes=15)

            _LOGGER.debug("Fetching Zählerstand data from %s to %s", start, end)

            all_readings = await self._fetch_meter_values(mid, start, end)

            if not all_readings:
                # Table parsed fine but held no rows: the gateway has no daily
                # values for this date (frozen meter / not yet recorded), not a
                # parse failure. The coordinator maps this to a repair issue.
                raise SmgwNoDataError(
                    f"No meter readings found for {target_date}"
                )

            all_readings += await self._fetch_midnight_neighbours(
                mid, all_readings, start, end
            )
            self._check_day_closed(target_date, all_readings)

            daily_data = self._process_readings(
                target_date, all_readings, zones, known_registers
            )
            if self._gateway_id is None:
                await self._read_gateway_id(target_date, target_meter_id)
            return daily_data

        finally:
            await self._logout()

    async def _fetch_meter_values(
        self, mid: str, start: datetime, end: datetime
    ) -> list[MeterReading]:
        """Request the table of meter values for a range (logged in)."""
        # Explicit datetime strings matching the SMGW form format.
        page = await self._post(
            {
                "action": "showMeterValues",
                "mid": mid,
                "from": start.strftime("%Y-%m-%d %H:%M:%S"),
                "to": end.strftime("%Y-%m-%d %H:%M:%S"),
            }
        )
        return self._parse_meter_values_table(page)

    async def _fetch_midnight_neighbours(
        self,
        mid: str,
        readings: list[MeterReading],
        start: datetime,
        end: datetime,
    ) -> list[MeterReading]:
        """The readings beyond a missing midnight, to interpolate it from.

        See :func:`midnight_neighbour_ranges`; an ordinary day costs no extra
        request. A failure is logged and leaves that boundary without a value,
        it never costs the rest of the day.
        """
        found: list[MeterReading] = []
        for first, last in midnight_neighbour_ranges(readings, start, end):
            _LOGGER.debug(
                "Midnight reading missing, fetching its neighbours %s .. %s",
                first, last,
            )
            try:
                found += await self._fetch_meter_values(mid, first, last)
            except SmgwClientError as err:
                _LOGGER.warning(
                    "Could not fetch the readings %s .. %s around a missing "
                    "midnight reading: %s",
                    first, last, err,
                )
        return found

    @staticmethod
    def _check_day_closed(
        target_date: date, readings: list[MeterReading]
    ) -> None:
        """Raise if the closing reading may still become available.

        That is the case while it is missing (or a placeholder), no later
        reading exists either, and midnight is less than the interpolation
        span ago.
        """
        closing = datetime.combine(target_date, time(0, 0, 1)) + timedelta(days=1)
        if _local_now() >= closing + INTERPOLATION_SPAN:
            return
        for obis in (OBIS_IMPORT, OBIS_EXPORT):
            own = measured_readings(readings, obis)
            if (
                own
                and resolve_boundary(own, closing) is None
                and not any(r.timestamp > closing for r in own)
            ):
                raise SmgwDayNotClosedError(
                    f"The closing reading ({obis}) for {target_date} is missing "
                    f"and no later reading is available yet"
                )

    async def async_download_cms(
        self,
        from_dt: datetime,
        to_dt: datetime,
        target_meter_id: str | None = None,
    ) -> tuple[bytes, str | None]:
        """Download the signed CMS export for the given range.

        Returns the raw PKCS#7/CMS bytes (the SMGW's tamper-evident original,
        identical to the web interface "Exportieren" button) together with the
        server-suggested filename from ``Content-Disposition`` if present. The
        bytes are not parsed.
        """
        async with self._lock:
            return await self._download_cms_locked(
                from_dt, to_dt, target_meter_id
            )

    async def _download_cms_locked(
        self,
        from_dt: datetime,
        to_dt: datetime,
        target_meter_id: str | None,
    ) -> tuple[bytes, str | None]:
        """Body of :meth:`async_download_cms`, run under ``self._lock``."""
        if from_dt >= to_dt:
            raise SmgwClientError("from_dt must be before to_dt")

        try:
            await self._login()
            content, filename = await self._export_meter_values(
                from_dt, to_dt, target_meter_id
            )
            # An empty body is not an error here: a range entirely before the
            # meter's first reading legitimately returns no CMS. run_export
            # turns "no data" into a clean user-facing message.
            _LOGGER.info(
                "Downloaded CMS export (%d bytes, filename=%s)",
                len(content), filename,
            )
            return content, filename
        finally:
            await self._logout()

    async def _export_meter_values(
        self,
        from_dt: datetime,
        to_dt: datetime,
        target_meter_id: str | None,
    ) -> tuple[bytes, str | None]:
        """``exportMeterValues`` inside an open session; notes the signer."""
        mid_dropdown, _meter_id = await self._navigate_to_meter(target_meter_id)
        mid = await self._get_meter_values_mid(mid_dropdown)

        from_str = from_dt.strftime("%Y-%m-%d %H:%M:%S")
        to_str = to_dt.strftime("%Y-%m-%d %H:%M:%S")
        _LOGGER.debug("Downloading CMS export %s .. %s", from_str, to_str)
        content, filename = await self._post_binary(
            {
                "action": "exportMeterValues",
                "mid": mid,
                "from": from_str,
                "to": to_str,
            },
            timeout=CMS_EXPORT_TIMEOUT,
        )
        self._remember_gateway_id(content)
        return content, filename

    async def _read_gateway_id(
        self, day: date, target_meter_id: str | None
    ) -> None:
        """Learn the gateway id from a 15-minute export in the open session.

        No page shows the id, only the signature of an export (see
        gateway_id.py). The nightly fetch calls this while the id is unknown,
        i.e. once after every start of Home Assistant; exports refresh it
        anyway. A failure is logged and never fails the nightly fetch.
        """
        start = datetime.combine(day, time(0, 0))
        try:
            await self._export_meter_values(
                start, start + timedelta(minutes=15), target_meter_id
            )
        except Exception as err:
            _LOGGER.info("Could not read the gateway id this time: %s", err)
            return
        if self._gateway_id is None:
            _LOGGER.info("The 15-minute export named no gateway id")

    async def async_export_log(
        self, from_dt: datetime, to_dt: datetime
    ) -> LogExportResult:
        """Download the signed consumer log for a range, split as needed.

        The log belongs to the login, not to a meter, so no meter is selected.
        A range the gateway refuses as too large is cut into equal time slices
        sized by the count it names, recursively, until every slice is
        accepted. Everything runs in one session: each login writes an entry
        into the very log being exported.
        """
        async with self._lock:
            return await self._export_log_locked(from_dt, to_dt)

    async def _export_log_locked(
        self, from_dt: datetime, to_dt: datetime
    ) -> LogExportResult:
        """Body of :meth:`async_export_log`, run under ``self._lock``."""
        if from_dt >= to_dt:
            raise SmgwClientError("from_dt must be before to_dt")

        state = _LogExportState()
        try:
            await self._login()
            await self._export_log_range(
                from_dt.replace(microsecond=0), to_dt.replace(microsecond=0), state
            )
        finally:
            await self._logout()
        _LOGGER.info(
            "Log export %s .. %s: %d file(s) in %d request(s), %d range(s) "
            "refused as too large",
            from_dt, to_dt, len(state.chunks), state.requests, len(state.refused),
        )
        return LogExportResult(
            chunks=state.chunks, refused=state.refused, requests=state.requests
        )

    async def _export_log_range(
        self, from_dt: datetime, to_dt: datetime, state: _LogExportState
    ) -> None:
        """Export one range, or split it and recurse (chronological order)."""
        kind, count, content = await self._request_log_export(
            from_dt, to_dt, state
        )
        if kind == "unknown" and state.relogins_left > 0:
            # The likeliest cause of an unexpected answer midway is an expired
            # session; one fresh login is cheap, a loop of them is not. No
            # logout first: an expired session cannot be logged out, and if
            # the cause was something else the retry fails and the export ends
            # with a clear error. (External review 2026-10-02 asked about the
            # missing logout; kept as is - the path runs at most once and has
            # never triggered on a real gateway.)
            state.relogins_left -= 1
            _LOGGER.debug("Unexpected log export answer, logging in again")
            await self._login()
            kind, count, content = await self._request_log_export(
                from_dt, to_dt, state
            )
        if kind == "cms":
            state.chunks.append(LogChunk(from_dt, to_dt, content))
            return
        if kind == "empty":
            return
        if kind == "unknown":
            snippet = content[:200].decode("utf-8", "replace")
            raise SmgwClientError(
                f"Unexpected answer to the log export {from_dt} .. {to_dt}: "
                f"{snippet!r}"
            )

        state.refused.append((from_dt, to_dt, count or 0))
        span = int((to_dt - from_dt).total_seconds())
        pieces = min(
            max(2, math.ceil((count or 0) / LOG_EXPORT_TARGET_ENTRIES)), span
        )
        if pieces < 2:
            raise SmgwLogLimitError(
                f"{count} log entries between {from_dt} and {to_dt}; the range "
                f"cannot be split any further"
            )
        inner = [
            from_dt + timedelta(seconds=span * i // pieces)
            for i in range(1, pieces)
        ]
        inner = _clear_of_dst_change(inner, from_dt, to_dt) or inner
        bounds = [from_dt, *inner, to_dt]
        _LOGGER.debug(
            "Gateway refused %s .. %s (%s entries), splitting into %d",
            from_dt, to_dt, count, len(bounds) - 1,
        )
        for start, end in zip(bounds, bounds[1:]):
            await self._export_log_range(start, end, state)

    async def _request_log_export(
        self, from_dt: datetime, to_dt: datetime, state: _LogExportState
    ) -> tuple[str, int | None, bytes]:
        """One ``exportLogData`` request, classified (see classify_log_export)."""
        if state.requests >= LOG_EXPORT_MAX_REQUESTS:
            raise SmgwLogLimitError(
                f"Log export needs more than {LOG_EXPORT_MAX_REQUESTS} requests"
            )
        state.requests += 1
        response = await self._send(
            {
                "action": "exportLogData",
                "from": from_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "to": to_dt.strftime("%Y-%m-%d %H:%M:%S"),
            }
        )
        kind, count = classify_log_export(response.content)
        if kind == "cms":
            self._remember_gateway_id(response.content)
        # Anything but a signed file is logged at INFO with what the gateway
        # actually said: how it answers an empty range was never observed,
        # and the status of a refusal was never captured.
        _LOGGER.log(
            logging.DEBUG if kind == "cms" else logging.INFO,
            "exportLogData %s .. %s -> %s%s (HTTP %s, %s, %d bytes): %s",
            from_dt, to_dt, kind,
            f" {count}" if count is not None else "",
            response.status_code,
            response.headers.get("content-type", "no content type"),
            len(response.content),
            "" if kind == "cms" else _visible_text(response.content),
        )
        return kind, count, response.content

    def _process_readings(
        self,
        target_date: date,
        readings: list[MeterReading],
        zones: TariffZones,
        known_registers: frozenset[str] = frozenset(),
    ) -> DailyData:
        """Process raw readings into DailyData with tariff calculations.

        ``zones`` defines the segment boundaries within the target day (the
        first at 00:00); the closing boundary is midnight of the following
        day. Each boundary reading is resolved within a tolerance window of
        +/- 7 minutes to match the 15-minute grid. Segments sharing a zone
        name are summed into one zone total.

        A boundary without a reading is interpolated from its neighbours (see
        :func:`interpolate_reading`). If that is not possible either, only the
        values that depend on it are ``None``; the day is rejected only when
        nothing usable is left in either register or the readings contradict
        each other. The gateway's placeholders count as missing readings.

        ``known_registers`` holds the OBIS codes this meter has delivered on
        earlier days. A register without a single reading on the target day
        then counts as a gap in the gateway's data instead of a meter that
        lacks it: see the two places where it is consulted.
        """
        next_day = target_date + timedelta(days=1)

        import_readings = measured_readings(readings, OBIS_IMPORT)
        export_readings = measured_readings(readings, OBIS_EXPORT)
        # A register the gateway lists only placeholders for exists, too.
        known_registers |= {r.obis_code for r in readings}

        # Target timestamps: every configured segment start (second :01, as
        # the SMGW records the daily closing values at 00:00:01) plus the
        # closing boundary at next-day midnight.
        boundary_times = [
            datetime(
                target_date.year, target_date.month, target_date.day,
                t.hour, t.minute, 1,
            )
            for t, _name in zones
        ]
        boundary_times.append(
            datetime(next_day.year, next_day.month, next_day.day, 0, 0, 1)
        )

        # Resolve each boundary reading (the full MeterReading, so we keep the
        # gateway's validity flag alongside the value).
        import_rs = [
            resolve_boundary(import_readings, bt) for bt in boundary_times
        ]
        export_a_r = resolve_boundary(export_readings, boundary_times[0])
        export_c_r = resolve_boundary(export_readings, boundary_times[-1])

        interpolated_import = {
            i: r
            for i, r in enumerate(import_rs)
            if isinstance(r, InterpolatedReading)
        }
        interpolated_export = {
            i: r
            for i, r in enumerate((export_a_r, export_c_r))
            if isinstance(r, InterpolatedReading)
        }
        for r in (*interpolated_import.values(), *interpolated_export.values()):
            _LOGGER.warning(
                "No reading of %s at %s; interpolated %.4f kWh from %s "
                "(%.4f) and %s (%.4f), at most %.4f kWh off",
                r.obis_code, r.timestamp, r.value,
                r.before.timestamp, r.before.value,
                r.after.timestamp, r.after.value, r.max_deviation,
            )
        missing: list[MissingReading] = []

        export_a = export_a_r.value if export_a_r is not None else None
        export_c = export_c_r.value if export_c_r is not None else None

        # An "invalid" status (SMGW "ist valide" = 2 / CMS = 4) means the gateway
        # itself flagged that measurement as untrustworthy. Log it for visibility
        # but keep using the value — behaviour is intentionally unchanged here
        # (observe-first). A placeholder ("not_present", 3) never gets here: it
        # counts as a missing reading.
        anchor_candidates = [
            (f"Import {bt:%H:%M} on {bt.date()}", r)
            for bt, r in zip(boundary_times, import_rs)
        ]
        anchor_candidates += [
            (f"Export 00:00 on {target_date}", export_a_r),
            (f"Export 00:00 on {next_day}", export_c_r),
        ]
        invalid_anchors = [
            label
            for label, r in anchor_candidates
            if r is not None and r.quality == "invalid"
        ]
        if invalid_anchors:
            _LOGGER.warning(
                "SMGW flagged anchor reading(s) as invalid for %s: %s "
                "(daily values are still computed from them)",
                target_date, ", ".join(invalid_anchors),
            )

        # At least one of import (1.8.0) or export (2.8.0) must be present;
        # otherwise the meter has no usable readings at all.
        if not import_readings and not export_readings:
            raise SmgwNoDataError(
                f"No import (1.8.0) or export (2.8.0) readings found "
                f"for {target_date}"
            )

        if OBIS_IMPORT in known_registers:
            # Meter has 1.8.0 data (consumption or bidirectional). A boundary
            # that is neither measured nor interpolated leaves the values
            # depending on it unknown. That includes a day without any 1.8.0
            # reading on a meter that delivered them before: publishing 0
            # would drop "Zählerstand Verbrauch Endstand Vortag" to 0, which
            # Home Assistant reads as a meter reset (total_increasing): the
            # next real reading would then be booked as consumption in full.
            import_boundaries = [
                r.value if r is not None else None for r in import_rs
            ]
            missing += [
                missing_reading(import_readings, OBIS_IMPORT, bt)
                for bt, r in zip(boundary_times, import_rs)
                if r is None
            ]
            if missing:
                names = ", ".join(
                    f"Import at {m.timestamp:%H:%M} on {m.timestamp.date()}"
                    for m in missing
                )
                # Usable is a day with a complete segment, a total or at
                # least the closing reading of one register. The feed-in does
                # not depend on 1.8.0 and is published without it.
                if (
                    import_boundaries[-1] is None
                    and export_c is None
                    and not any(
                        a is not None and b is not None
                        for a, b in zip(import_boundaries, import_boundaries[1:])
                    )
                ):
                    all_timestamps = sorted(
                        set(r.timestamp for r in import_readings + export_readings)
                    )
                    # Readings exist but not at the required target timestamps:
                    # an incomplete day, not broken HTML. Treat as "no usable
                    # data" (self-healing repair issue), not a parse failure.
                    raise SmgwNoDataError(
                        f"Missing required meter readings: {names}. "
                        f"Available timestamps: {all_timestamps}"
                    )
                _LOGGER.warning(
                    "Missing meter readings for %s that cannot be "
                    "interpolated: %s — the values that depend on them stay "
                    "unknown",
                    target_date, names,
                )
        else:
            # Export-only meter (e.g. dedicated PV-production meter on a
            # Modul-2 SMGW where the production meter only exposes 2.8.0).
            # Treat consumption as zero, symmetrically to the export-only
            # fallback handled for the inverse case below.
            _LOGGER.info(
                "No import (1.8.0) readings found for %s — "
                "assuming no consumption (export-only meter)",
                target_date,
            )
            import_boundaries = [0.0] * len(boundary_times)

        # Export readings are optional: a meter that has never delivered a
        # 2.8.0 reading has no feed-in (no PV system), which is a real 0.
        # A meter that has delivered them before (known_registers) but has
        # none today, or one that lacks one of the two midnight readings, is
        # a different case: that day's feed-in is UNKNOWN. Publishing 0 instead
        # would book a wrong day into the statistics and, with the closing
        # reading missing, publish the day's opening reading as "Endstand
        # Vortag" (the mistake of issue #35). The import values do not depend
        # on 2.8.0 and are published as usual; a reading that is there (e.g.
        # the closing one) is published too.
        if not export_readings and OBIS_EXPORT in known_registers:
            # The meter has delivered feed-in before: a day without any 2.8.0
            # reading is a gap, and 0 would drop "Zählerstand Einspeisung
            # Endstand Vortag" to 0 - a meter reset for Home Assistant, which
            # would then book the next real reading as feed-in in full.
            _LOGGER.warning(
                "No feed-in (2.8.0) readings for %s, although this meter "
                "delivered them before — feed-in of that day stays unknown, "
                "consumption values are not affected",
                target_date,
            )
            missing += [
                missing_reading([], OBIS_EXPORT, bt)
                for bt in (boundary_times[0], boundary_times[-1])
            ]
        elif not export_readings:
            _LOGGER.info(
                "No export (2.8.0) readings found for %s — "
                "assuming no feed-in (no PV system)",
                target_date,
            )
            export_a = 0.0
            export_c = 0.0
        elif export_a is None or export_c is None:
            missing += [
                missing_reading(export_readings, OBIS_EXPORT, bt)
                for bt, value in (
                    (boundary_times[0], export_a),
                    (boundary_times[-1], export_c),
                )
                if value is None
            ]
            missing_export = [
                f"Export 00:00 on {day}"
                for day, value in ((target_date, export_a), (next_day, export_c))
                if value is None
            ]
            _LOGGER.warning(
                "Missing feed-in reading(s) for %s: %s — feed-in of that day "
                "stays unknown, consumption values are not affected",
                target_date, ", ".join(missing_export),
            )

        # Segment diff = boundary[i+1] - boundary[i]; segments sharing a zone
        # name are summed into one zone total (insertion order = order of
        # first appearance in the config, which fixes the slot_{n} index).
        # Every single segment must be non-negative on a cumulative register —
        # checked BEFORE summing, because grouping could otherwise mask an
        # impossible negative window behind positive windows of the same zone.
        # A segment with an unknown end leaves its zone unknown.
        zone_totals: dict[str, float | None] = {}
        interpolated_zones: dict[str, list[InterpolatedReading]] = {}
        for i, (start, name) in enumerate(zones):
            for index in (i, i + 1):
                source = interpolated_import.get(index)
                sources = interpolated_zones.setdefault(name, [])
                if source is not None and source not in sources:
                    sources.append(source)
            opening, closing = import_boundaries[i], import_boundaries[i + 1]
            if opening is None or closing is None:
                zone_totals[name] = None
                continue
            diff = closing - opening
            if -NEGATIVE_TOLERANCE_KWH < diff < 0.0:
                diff = 0.0  # rounding artifact on 4-decimal register values
            elif diff < 0.0:
                end = (
                    zones[i + 1][0].strftime("%H:%M")
                    if i + 1 < len(zones)
                    else "24:00"
                )
                raise SmgwNoDataError(
                    f"Negative segment value for {target_date} "
                    f"({start:%H:%M}-{end}, zone '{name}'): {diff:.4f} kWh "
                    f"— meter readings are inconsistent (e.g. meter swap or "
                    f"register reset); keeping previous state"
                )
            so_far = zone_totals.get(name, 0.0)
            zone_totals[name] = None if so_far is None else so_far + diff
        zone_totals = {
            name: None if val is None else round(val, 4)
            for name, val in zone_totals.items()
        }

        # The same check across a boundary without a value.
        known = [value for value in import_boundaries if value is not None]
        if any(b - a <= -NEGATIVE_TOLERANCE_KWH for a, b in zip(known, known[1:])):
            raise SmgwNoDataError(
                f"Import readings run backwards on {target_date} — meter "
                f"readings are inconsistent (e.g. meter swap or register "
                f"reset); keeping previous state"
            )

        first, last = import_boundaries[0], import_boundaries[-1]
        daily_import_total = (
            round(last - first, 4)
            if first is not None and last is not None
            else None
        )
        daily_export_total = (
            round(export_c - export_a, 4)
            if export_a is not None and export_c is not None
            else None
        )

        # Negative daily deltas on a cumulative register are impossible.
        # Within the rounding band -> clamp to 0; materially negative ->
        # reject the whole day (self-healing repair issue, previous sensor
        # values are kept) instead of publishing a plausible-looking nonsense
        # value into the long-term statistics (e.g. after a meter swap the
        # new register starts near 0, making C - A hugely negative).
        def _clamp(value: float | None) -> float | None:
            if value is None:
                return None
            return 0.0 if -NEGATIVE_TOLERANCE_KWH < value < 0.0 else value

        zone_totals = {name: _clamp(val) for name, val in zone_totals.items()}
        daily_import_total = _clamp(daily_import_total)
        daily_export_total = _clamp(daily_export_total)

        checks = [
            (f"Zone '{name}' import", val)
            for name, val in zone_totals.items()
        ]
        checks += [
            ("Total import", daily_import_total),
            ("Total export", daily_export_total),
        ]
        negative = [
            f"{label}={val:.4f} kWh"
            for label, val in checks
            if val is not None and val < 0
        ]
        if negative:
            raise SmgwNoDataError(
                f"Negative daily value(s) for {target_date}: "
                f"{', '.join(negative)} — meter readings are inconsistent "
                f"(e.g. meter swap or register reset); keeping previous state"
            )

        # Reconciliation: the zone totals telescope to the daily total by
        # construction; a larger gap can only come from rounding gone wrong.
        if daily_import_total is not None and None not in zone_totals.values():
            zone_sum = round(sum(zone_totals.values()), 4)
            if abs(zone_sum - daily_import_total) > 0.01:
                _LOGGER.warning(
                    "Zone totals (%.4f kWh) do not add up to the daily total "
                    "(%.4f kWh) for %s",
                    zone_sum, daily_import_total, target_date,
                )

        return DailyData(
            date=target_date,
            import_boundaries=import_boundaries,
            export_midnight=export_a,
            export_next_midnight=export_c,
            zone_totals=zone_totals,
            daily_import_total=daily_import_total,
            daily_export_total=daily_export_total,
            raw_readings=readings,
            interpolated_import=interpolated_import,
            interpolated_export=interpolated_export,
            interpolated_zones={
                name: sources
                for name, sources in interpolated_zones.items()
                if sources
            },
            missing=missing,
        )
