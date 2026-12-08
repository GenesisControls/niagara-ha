"""oBIX client for Niagara 4 stations.

Connects over HTTP/HTTPS using Basic auth and reads/writes points
via the oBIX REST interface (XML over HTTP).

Supports oBIX Watches for efficient change-only polling (1 request per cycle
instead of N individual GETs) and Batch reads for bulk operations.
"""

import logging
import re
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

# Parsing is defused; ET above is kept for the Element type annotations.
#
# This is not a theoretical hardening. Verified on CPython 3.12.10:
# ET.fromstring REFUSES an external entity (so no file disclosure) but
# EXPANDS internal ones, so a DOCTYPE with nested entity definitions in an
# oBIX response expands without bound and exhausts the add-on's memory.
# The documents parsed here come off the network from the station, which is
# the untrusted side of this process' only trust boundary -- and on a plain
# http:// station anything on the path can supply them. defusedxml refuses
# entity declarations outright, which costs nothing: oBIX has no legitimate
# use for a DTD.
from defusedxml.ElementTree import fromstring as _defused_fromstring
from dataclasses import dataclass, field
from typing import Optional

import requests
import urllib3
from requests.auth import HTTPBasicAuth

import alarms
import histories

logger = logging.getLogger(__name__)

OBIX_NS = "http://obix.org/ns/schema/1.0"
NS = {"o": OBIX_NS}

#: Default ports, so http://host and http://host:80 compare equal.
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(url: str) -> tuple[str, str, int] | None:
    """(scheme, host, port) for `url`, or None if it has no absolute origin.

    Used to check that a URL the *station* supplied still points at the
    station. See _create_watch for why that check has to exist.
    """
    parts = urlsplit(url)
    if not parts.scheme or not parts.hostname:
        return None
    port = parts.port or _DEFAULT_PORTS.get(parts.scheme.lower())
    if port is None:
        return None
    return (parts.scheme.lower(), parts.hostname.lower(), port)


WATCH_POINTS_PER_BATCH = 500
WATCH_LEASE_MULTIPLIER = 3

OBIX_UNIT_MAP = {
    "celsius": "°C",
    "fahrenheit": "°F",
    "percent": "%",
    "kilowatt": "kW",
    "watt": "W",
    "kilowatt_hour": "kWh",
    "watt_hour": "Wh",
    "volt": "V",
    "ampere": "A",
    "hertz": "Hz",
    "pascal": "Pa",
    "kilopascal": "kPa",
    "pounds_per_square_inch": "psi",
    "cubic_feet_per_minute": "cfm",
    "liters_per_second": "l/s",
    "gallons_per_minute": "gpm",
    "revolutions_per_minute": "rpm",
    "inches_of_water": "in. w.c.",
    "millibar": "mbar",
    "bar": "bar",
    "degree": "°",
    "cubic_meter": "m³",
    "cubic_meters_per_hour": "m³/h",
    "liter": "L",
    "liters_per_hour": "L/h",
    "gallon": "gal",
    "cubic_foot": "ft³",
    "megawatt_hour": "MWh",
    "gigajoule": "GJ",
    "megajoule": "MJ",
    "british_thermal_unit": "BTU",
    "cubic_feet_per_hour": "ft³/h",
    "kilowatt_hours": "kWh",
    "megawatt_hours": "MWh",
    "watt_hours": "Wh",
    "kilowatts": "kW",
    "watts": "W",
    "volts": "V",
    "amperes": "A",
    "amps": "A",
    "degrees_celsius": "°C",
    "degrees_fahrenheit": "°F",
    "minute": "min",
    "minutes": "min",
    "hour": "h",
    "second": "s",
    "kilovolt_ampere": "kVA",
    "kilovolt_amperes": "kVA",
    "volt_ampere": "VA",
    "kilovolt_ampere_reactive": "kvar",
}


def _normalize_unit(raw: str) -> str | None:
    unit_name = raw.rsplit("/", 1)[-1] if "/" in raw else raw
    unit_name = unit_name.replace("obix:", "").strip()
    if not unit_name or unit_name.lower() == "null":
        return None
    key = unit_name.lower().replace(" ", "_")
    return OBIX_UNIT_MAP.get(unit_name, OBIX_UNIT_MAP.get(key, unit_name))


# oBIX value-object tags. Anything else in a Watch values list (notably <err>)
# is not a reading and must not be counted as one.
WATCH_VALUE_TAGS = frozenset({
    "real", "int", "bool", "str", "enum",
    "abstime", "reltime", "date", "time", "uri",
})

# If more than this fraction of subscribed points come back rejected, the Watch
# service is not usable for this station and legacy polling is used instead.
WATCH_REJECT_THRESHOLD = 0.5

# Niagara reports a point's status inside its display string as a brace
# group — "22.7 °C {ok}", "0.00 °C {stale}" — and leaves the oBIX status
# attribute empty. Reading only that attribute made every point look healthy,
# including dozens of rooms frozen at 0.0 °C because their BACnet proxy had
# stopped updating.
_DISPLAY_STATUS_RE = re.compile(r"\{([^}]*)\}")

# Ordered worst-first: a point can carry several flags at once.
_STATUS_PRECEDENCE = (
    "fault", "down", "disabled", "stale", "overridden", "alarm", "ok",
)


def _xml_attr(value: str) -> str:
    """Escape a value for an XML attribute.

    Its own copy rather than an import from writer: writer sits above this
    module and decides whether a write may happen, so this module must not
    depend on it. Three lines is cheaper than the wrong dependency direction.
    """
    return (
        str(value)
        .replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _status_from_display(display: str) -> Optional[str]:
    """Extract the worst status flag Niagara put in a display string."""
    if not display:
        return None
    match = _DISPLAY_STATUS_RE.search(display)
    if not match:
        return None
    flags = {f.strip().lower() for f in match.group(1).split(",") if f.strip()}
    if not flags:
        return None
    for candidate in _STATUS_PRECEDENCE:
        if candidate in flags:
            return candidate
    return sorted(flags)[0]


# Niagara facets carry the station's own display precision, e.g.
# "units=u:celsius;°C;(K);+273.15;|precision=i:1". Without it a float32 value
# reaches Home Assistant as 22.700000762939453.
_PRECISION_RE = re.compile(r"precision=i:(\d+)")


def _precision_from_facets(facets: str) -> Optional[int]:
    if not facets:
        return None
    match = _PRECISION_RE.search(facets)
    if not match:
        return None
    try:
        precision = int(match.group(1))
    except ValueError:
        return None
    return precision if 0 <= precision <= 6 else None


# A writable point's range, for the Home Assistant `number` entity's own
# min and max. Without it HA falls back to 0-100, which is wrong for every
# temperature setpoint in a building and dangerous for a few of them.
#
# Two sources, in order. oBIX puts `min` and `max` on the value element
# itself, which is the standard and is preferred. Niagara also writes them
# into the facets string, e.g. "min=d:10.0|max=d:30.0", which is the fallback
# for a station that only populates the facets.
#
# The number may carry an exponent: an unbounded facet comes back as the float32 limits, written
# as 3.4028234663852886E38, and stopping the match before the E would
# read that as 3.4 and offer it as a real maximum.
_FACET_NUM = r"(-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)"
_FACET_MIN_RE = re.compile(r"(?:^|\|)min=[a-z]:" + _FACET_NUM)
_FACET_MAX_RE = re.compile(r"(?:^|\|)max=[a-z]:" + _FACET_NUM)


def _float_or_none(raw) -> Optional[float]:
    if raw is None or raw == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    # Niagara writes an unbounded facet as the float32 limits. Treating those
    # as a real range gives a number box spanning 3.4e38, which is no more
    # useful than none at all and looks like a bug.
    return None if abs(value) >= 1e30 else value


def _range_from_facets(facets: str) -> tuple[Optional[float], Optional[float]]:
    if not facets:
        return None, None
    low = _FACET_MIN_RE.search(facets)
    high = _FACET_MAX_RE.search(facets)
    return (
        _float_or_none(low.group(1)) if low else None,
        _float_or_none(high.group(1)) if high else None,
    )


# Niagara distinguishes a commandable point from a read-only one by its
# contract, not by an oBIX writable attribute — control:NumericWritable
# against control:NumericPoint. No point on this station carries a writable
# attribute at all, so reading only that marked every point writable.
_WRITABLE_CONTRACT = "Writable"


def _is_writable(contract: str | None, elem: ET.Element) -> bool:
    if elem.get("writable") == "true":
        return True
    return _WRITABLE_CONTRACT in (contract or "")


SKIP_POINT_NAMES = frozenset({
    # Station metadata
    "stationName", "hostName", "hostId",
    "platformVersion", "niagaraVersion", "softwareVersion",
    "osName", "osVersion", "osArch",
    "vmName", "vmVersion", "vmVendor",
    "timeZoneId", "stationStartTime",
    # Device/driver metadata
    "vendorName", "modelName", "serialNumber",
    "firmwareVersion", "hardwareVersion",
    "healthStatus", "health", "faultCause",
    "deviceName", "driverName",
    # Polling/tuning config
    "pollFrequency", "pollEnabled", "pollRate",
    "tuningPolicyRef", "tuningPolicyName", "tuningPolicy",
    # Point internal properties
    "proxyExt", "conversion", "deviceFacets",
    "facets", "icon", "href",
    "enabled", "overridden", "actions",
    "watchCount", "lease",
    "type", "is", "display", "displayName",
    # Point sub-properties (metadata, not real BMS values)
    "readValue", "writeValue",
    "subscriptionStatus", "pointId",
    "fallbackValue", "statusText",
    "priorityArray", "inAlarm", "ackState",
    # Priority array inputs
    "in1", "in2", "in3", "in4", "in5", "in6", "in7", "in8",
    "in9", "in10", "in11", "in12", "in13", "in14", "in15", "in16",
})


@dataclass
class NiagaraPoint:
    path: str
    name: str
    value: Optional[str] = None
    status: Optional[str] = None
    display: Optional[str] = None
    point_type: str = "unknown"
    unit: Optional[str] = None
    writable: bool = False
    precision: Optional[int] = None
    #: The point's own range, where the station declares one. Used for the
    #: Home Assistant number entity's min and max.
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    enum_range: list[str] = field(default_factory=list)


class ObixError(Exception):
    pass


#: How far below `/config/` discovery walks. Ten was not enough: a station
#: here re-created its main incoming meter as an imported subtree —
#: `.../points/SiteBMS/Electrical/MainMeter/OtherBMS/Electrical/MainMeter/` —
#: which puts the points themselves at depth 11. The walk found 1,938 points
#: at depth 10 and none at all below, and said nothing about it.
#:
#: Raised with room for one more nesting rather than to the first number
#: that worked, because a proxy of a proxy is evidently something this
#: estate does.
MAX_DISCOVERY_DEPTH = 13


class ObixClient:
    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        port: int = 443,
        use_https: bool = True,
        verify_ssl: bool = False,
    ):
        scheme = "https" if use_https else "http"
        self._base_url = f"{scheme}://{host}:{port}/obix"
        # The server-root path the oBIX service is mounted at.
        self._obix_prefix = "/obix"
        self._auth = HTTPBasicAuth(username, password)
        self._session = requests.Session()
        self._session.auth = self._auth
        self._session.verify = verify_ssl
        if not verify_ssl:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        self._session.headers.update({"Accept": "text/xml", "Content-Type": "text/xml"})
        self._connected = False
        self._watch_uri: Optional[str] = None
        self._watch_consecutive_failures = 0
        self._watch_points: set[str] = set()
        self._has_watch_service = False
        self._has_batch_service = False
        self._alarm_subject: Optional[str] = None
        self._alarm_query_op: Optional[str] = None
        self._history_service: Optional[str] = None
        # Point path -> the history name its extension declares. Filled
        # during discovery, which is the only time the extensions are read.
        self._history_links: dict[str, str] = {}
        self._consecutive_full_failures = 0
        self._watch_rejected = 0

    @property
    def connected(self) -> bool:
        return self._connected

    def test_connection(self) -> bool:
        try:
            resp = self._session.get(f"{self._base_url}/about/", timeout=10)
            resp.raise_for_status()
            root = self._parse(resp.text)
            self._connected = True
            logger.info("Connected to Niagara at %s", self._base_url)
            self._detect_services()
            return True
        except requests.RequestException as e:
            self._connected = False
            logger.error("Connection failed: %s", e)
            return False

    def _detect_services(self) -> None:
        try:
            root = self._get("/")
            for child in root:
                tag = child.tag.replace(f"{{{OBIX_NS}}}", "")
                name = child.get("name", "")
                if name == "watchService" or "WatchService" in child.get("is", ""):
                    self._has_watch_service = True
                if name == "batch":
                    self._has_batch_service = True
            self._alarm_subject = alarms.find_alarm_subject(root)
            self._alarm_query_op = None
            self._history_service = histories.find_history_service(root)
            logger.info(
                "oBIX services: Watch=%s, Batch=%s, Alarms=%s, Histories=%s",
                self._has_watch_service, self._has_batch_service,
                self._alarm_subject or "not advertised",
                self._history_service or "not advertised",
            )
        except (ObixError, requests.RequestException) as e:
            logger.debug("Could not detect services from lobby: %s", e)

    # -- Low-level HTTP ------------------------------------------------

    def _obix_href(self, path: str) -> str:
        """Stored path to the href the oBIX server names it by.

        Points are stored relative to the oBIX root ("/config/..."), because
        every GET is base_url + path and base_url already ends in /obix. A
        Watch URI is resolved against the server root instead, so it needs the
        prefix — without it Niagara rejects every subscription with BadUriErr,
        which is what made the Watch look unsupported here.
        """
        if path.startswith(self._obix_prefix):
            return path
        return self._obix_prefix + path

    def _stored_path(self, href: str) -> str:
        """The inverse: an href from a Watch response back to a stored path."""
        for prefix in (f"{self._base_url}", self._obix_prefix):
            if href.startswith(prefix):
                return href[len(prefix):] or "/"
        return href

    @staticmethod
    def _parse(text: str) -> ET.Element:
        """An oBIX document from a response body, or ObixError if it is one.

        Every response in this client goes through here, which is the point:
        an `err` root is how oBIX reports a permissions problem or a bad path,
        and it arrives as HTTP 200, so a caller that only checks the status
        code reads a refusal as a success.

        Two known gaps are deliberately still open here, and both are recorded
        in docs/REVIEW-FINDINGS.md rather than fixed in a commit about XML
        entities -- this helper exists so each has one place to land:

        * An empty body raises ET.ParseError, which no caller catches, so a
          write that the station DID apply is reported as a failure.
        * Any parseable non-oBIX document passes. An HTML login page at
          HTTP 200 makes write_point and test_connection both return True.
        """
        root = _defused_fromstring(text)
        if root.tag == f"{{{OBIX_NS}}}err":
            raise ObixError(root.get("display", "Unknown oBIX error"))
        return root

    def _get(self, path: str) -> ET.Element:
        url = f"{self._base_url}{path}"
        resp = self._session.get(url, timeout=30)
        resp.raise_for_status()
        root = self._parse(resp.text)
        return root

    def _post(self, path: str, body: str) -> ET.Element:
        url = f"{self._base_url}{path}"
        resp = self._session.post(url, data=body, timeout=30)
        resp.raise_for_status()
        root = self._parse(resp.text)
        return root

    def _post_url(self, url: str, body: str) -> ET.Element:
        resp = self._session.post(url, data=body, timeout=30)
        resp.raise_for_status()
        root = self._parse(resp.text)
        return root

    # -- Alarms --------------------------------------------------------

    @property
    def alarm_subject(self) -> Optional[str]:
        return self._alarm_subject

    def _resolve_service_href(self, href: str) -> str:
        """An absolute or relative service href as a path this client can GET.

        Shared by the alarm subject and the history service: both are
        advertised in the lobby, and both have appeared as a bare relative
        href on one station and a fully qualified URL on another.
        """
        if href.startswith("http://") or href.startswith("https://"):
            if href.startswith(self._base_url):
                return href[len(self._base_url):] or "/"
            return href
        if href.startswith(self._obix_prefix):
            return href[len(self._obix_prefix):] or "/"
        if href.startswith("/"):
            return href
        return "/" + href

    def _resolve_op_href(self, object_path: str, href: str) -> str:
        """An operation's href as a path this client can POST to.

        Operations are advertised relative to the object that carries them,
        so they are resolved against it rather than against the oBIX root.
        An absolute URL or a root-relative path is taken as given.
        """
        if href.startswith("http://") or href.startswith("https://"):
            return self._resolve_service_href(href)
        if href.startswith("/"):
            return self._resolve_service_href(href)
        return object_path.rstrip("/") + "/" + href.lstrip("./")

    def _find_alarm_query_op(self) -> Optional[str]:
        """The href of the alarm subject's query operation.

        Cached: the subject object is fetched once per connection, not once
        per poll. Dropping the connection clears it, which is also what a
        rescan does, so a station that gains the alarm service while the
        add-on is running is picked up on the next reconnect.
        """
        if self._alarm_query_op:
            return self._alarm_query_op
        if not self._alarm_subject:
            return None
        subject_path = self._resolve_service_href(self._alarm_subject)
        try:
            subject = self._get(subject_path)
        except (ObixError, requests.RequestException, ET.ParseError) as e:
            logger.warning("Could not read the alarm subject: %s", e)
            return None
        for child in subject:
            if child.get("name") != "query":
                continue
            href = child.get("href")
            if href:
                # Niagara advertises the op as a bare "~alarmQuery/",
                # relative to the subject. Treating it as root-relative
                # posts to /obix/~alarmQuery/, which the station answers
                # with "Cannot find lobby agent for obix:alarmQuery".
                self._alarm_query_op = self._resolve_op_href(
                    subject_path, href,
                )
                return self._alarm_query_op
        logger.info(
            "The alarm subject at %s advertises no query operation",
            subject_path,
        )
        return None

    def query_alarms(self, limit: int = 200) -> list["alarms.AlarmRecord"]:
        """The station's current alarms, or an empty list if it has none.

        Returns empty both when the station is clear and when it does not
        expose alarming at all — probe_alarms() is what distinguishes the
        two, because a caller polling this every interval should not have to.
        """
        op = self._find_alarm_query_op()
        if not op:
            return []
        try:
            root = self._post(op, alarms.build_filter(limit))
        except (ObixError, requests.RequestException, ET.ParseError) as e:
            logger.warning("Alarm query failed: %s", e)
            return []
        return alarms.parse_alarm_list(root, self._stored_path)

    def probe_alarms(self) -> dict:
        """What the station exposes for alarming, and why not when it does not.

        Every step is reported separately. "No alarms" has at least four
        causes — the driver is not exporting the alarm service, the oBIX user
        lacks permission to it, the station genuinely has none, or the
        records came back in a shape the parser did not recognise — and they
        are indistinguishable from an empty list.
        """
        report: dict = {
            "connected": self._connected,
            "subject_advertised": self._alarm_subject,
            "subject_readable": False,
            "query_op": None,
            "record_count": 0,
            "sample": None,
            "error": None,
        }
        if not self._connected:
            report["error"] = "not connected to the station"
            return report
        if not self._alarm_subject:
            report["error"] = (
                "The oBIX lobby advertises no obix:AlarmSubject. In Workbench, "
                "check the oBIX export on the station and that the oBIX user's "
                "permissions include the alarm service."
            )
            return report

        subject_path = self._resolve_service_href(self._alarm_subject)
        try:
            subject = self._get(subject_path)
            report["subject_readable"] = True
            report["subject_children"] = [
                {"name": c.get("name"), "is": c.get("is"), "href": c.get("href")}
                for c in subject
            ]
        except (ObixError, requests.RequestException, ET.ParseError) as e:
            report["error"] = f"reading {subject_path} failed: {e}"
            return report

        op = self._find_alarm_query_op()
        report["query_op"] = op
        if not op:
            report["error"] = (
                "The alarm subject exposes no query operation, so the current "
                "alarms cannot be listed."
            )
            return report

        try:
            root = self._post(op, alarms.build_filter(25))
        except (ObixError, requests.RequestException, ET.ParseError) as e:
            report["error"] = f"the alarm query failed: {e}"
            return report

        records = alarms.parse_alarm_list(root, self._stored_path)
        report["record_count"] = len(records)
        report["summary"] = alarms.summarise(records)
        if records:
            report["sample"] = [r.to_dict() for r in records[:3]]

        # The raw reply always, not only when nothing parsed. A record that
        # parses but comes back with no source is the harder problem of the
        # two, and it looks like success from here.
        raw = ET.tostring(root, encoding="unicode")
        report["raw"] = raw[:4000]
        report["raw_truncated"] = len(raw) > 4000
        return report

    # -- Histories -----------------------------------------------------

    @property
    def history_service(self) -> Optional[str]:
        return self._history_service

    @property
    def history_links(self) -> dict:
        """Point path -> history name, as the station declares it."""
        return dict(self._history_links)

    def _history_path(self, name: str) -> str:
        """The path a history is readable at, from its name."""
        base = self._resolve_service_href(self._history_service or "/histories/")
        return f"{base.rstrip('/')}/{histories.normalise_history_name(name)}/"

    def discover_histories(self) -> list["histories.HistoryMeta"]:
        """Every history the station advertises.

        Names and hrefs only. The record count and date range need a read of
        each history, and a station with four thousand trends would take
        minutes to describe them all, so the screen asks for those one at a
        time.
        """
        if not self._history_service:
            return []
        path = self._resolve_service_href(self._history_service)
        try:
            root = self._get(path)
        except (ObixError, requests.RequestException, ET.ParseError) as e:
            logger.warning("Could not list histories: %s", e)
            return []

        # The service lists one history *device* per station, each of which
        # has to be fetched to see the trends under it — the listing is a
        # level deep, not a flat catalogue, so reading only the top gave a
        # station with thousands of trends a count of zero.
        found: list[histories.HistoryMeta] = []
        for device, device_path in histories.history_devices(root):
            resolved = self._resolve_op_href(path, device_path)
            try:
                child = self._get(resolved)
            except (ObixError, requests.RequestException, ET.ParseError) as e:
                logger.debug("Could not list histories under %s: %s", device, e)
                continue
            found.extend(histories.parse_history_list(child, prefix=device))

        if not found:
            found = histories.parse_history_list(root)
        logger.info("Station advertises %d histories", len(found))
        return found

    def read_history(self, name: str) -> Optional["histories.HistoryMeta"]:
        """One history's own description of itself."""
        if not self._history_service:
            return None
        path = self._history_path(name)
        try:
            root = self._get(path)
        except (ObixError, requests.RequestException, ET.ParseError) as e:
            logger.debug("Could not read history %s: %s", name, e)
            return None
        meta = histories.parse_history_meta(root, name)
        if meta.query_href:
            meta.query_href = self._resolve_op_href(path, meta.query_href)
        elif meta.has_query:
            meta.query_href = f"{path.rstrip('/')}/~historyQuery/"
        return meta

    def query_history(
        self, name: str, start=None, end=None, limit: int = histories.MAX_RECORDS,
    ) -> list["histories.HistoryRecord"]:
        """Samples from one history over a window.

        The window is always bounded. An unbounded query against a station
        holding years of one-minute trend is how a JACE stops answering
        anything else, which on a live building matters more than a graph.
        """
        meta = self.read_history(name)
        if meta is None or not meta.query_href:
            logger.info("History %s exposes no query operation", name)
            return []
        body = histories.build_history_filter(start, end, limit)
        try:
            root = self._post(meta.query_href, body)
        except (ObixError, requests.RequestException, ET.ParseError) as e:
            logger.warning("History query failed for %s: %s", name, e)
            return []
        records = histories.parse_history_records(root)
        logger.debug("History %s returned %d records", name, len(records))
        return records

    def probe_histories(self) -> dict:
        """What the station exposes for trend logs, and why not when it does not.

        Same reasoning as the alarm probe: an empty history list has several
        causes that are indistinguishable from the outside, and the one that
        bites is the oBIX user lacking read on the history service while
        everything else works.
        """
        report: dict = {
            "connected": self._connected,
            "service_advertised": self._history_service,
            "service_readable": False,
            "history_count": 0,
            "linked_points": len(self._history_links),
            "sample": None,
            "error": None,
        }
        if not self._connected:
            report["error"] = "not connected to the station"
            return report
        if not self._history_service:
            report["error"] = (
                "The oBIX lobby advertises no obix:HistoryService. In "
                "Workbench, check that the oBIX export includes histories "
                "and that the oBIX user has read permission on them."
            )
            return report

        path = self._resolve_service_href(self._history_service)
        try:
            root = self._get(path)
            report["service_readable"] = True
        except (ObixError, requests.RequestException, ET.ParseError) as e:
            report["error"] = f"reading {path} failed: {e}"
            return report

        found = self.discover_histories()
        report["history_count"] = len(found)
        if found:
            report["sample"] = [m.to_dict() for m in found[:5]]
        else:
            raw = ET.tostring(root, encoding="unicode")
            report["raw"] = raw[:4000]
            report["raw_truncated"] = len(raw) > 4000
        return report

    # -- Watch Service -------------------------------------------------

    def _create_watch(self, poll_interval: int = 30) -> bool:
        try:
            root = self._post("/watchService/make/", '<obj/>')
            watch_href = root.get("href")
            if not watch_href:
                logger.warning("Watch created but no href returned")
                return False

            if watch_href.startswith("http"):
                # The station chose this URL, and every Watch request after
                # this one is a POST to it with the session's HTTP Basic
                # credentials attached -- requests applies session auth to
                # whatever host it is given. So an absolute href pointing
                # somewhere else would hand the oBIX user's password to a host
                # of the station's choosing. That needs either a compromised
                # station or a MITM, and a MITM is realistic here because this
                # client is routinely configured with TLS verification off.
                #
                # Refusing is cheap: the caller already falls back to reading
                # points directly when no Watch can be made.
                if _origin(watch_href) != _origin(self._base_url):
                    logger.error(
                        "Refusing the Watch: the station returned an href on "
                        "another host (%s). Reading points directly instead.",
                        _origin(watch_href),
                    )
                    return False
                self._watch_uri = watch_href
            elif watch_href.startswith("/obix"):
                self._watch_uri = f"{self._base_url.rsplit('/obix', 1)[0]}{watch_href}"
            else:
                self._watch_uri = f"{self._base_url}{watch_href}"

            self._watch_uri = self._watch_uri.rstrip("/") + "/"

            lease_seconds = poll_interval * WATCH_LEASE_MULTIPLIER
            lease_val = f"PT{lease_seconds}S"
            try:
                self._session.put(
                    f"{self._watch_uri}lease/",
                    data=f'<reltime val="{lease_val}"/>',
                    timeout=10,
                )
            except requests.RequestException:
                pass

            self._watch_points.clear()
            logger.info("Created oBIX Watch at %s (lease=%s)", watch_href, lease_val)
            return True
        except (ObixError, requests.RequestException) as e:
            logger.warning("Failed to create Watch: %s", e)
            return False

    def _watch_add(self, paths: list[str]) -> dict[str, dict]:
        if not self._watch_uri:
            return {}

        results = {}
        for i in range(0, len(paths), WATCH_POINTS_PER_BATCH):
            batch = paths[i:i + WATCH_POINTS_PER_BATCH]
            uri_elements = "".join(
                f'<uri val="{self._obix_href(p)}"/>' for p in batch
            )
            body = f'<obj is="obix:WatchIn"><list name="hrefs">{uri_elements}</list></obj>'

            try:
                root = self._post_url(f"{self._watch_uri}add/", body)
                values_list = root.find(f".//{{{OBIX_NS}}}list[@name='values']")
                if values_list is None:
                    values_list = root.find(f".//{{{OBIX_NS}}}list")
                if values_list is not None:
                    for child in values_list:
                        parsed = self._parse_watch_element(child)
                        if parsed:
                            results[parsed["path"]] = parsed
                self._watch_points.update(batch)
                logger.debug("Watch.add: added %d points (batch %d)", len(batch), i // WATCH_POINTS_PER_BATCH + 1)
            except (ObixError, requests.RequestException) as e:
                logger.warning("Watch.add failed for batch %d: %s", i // WATCH_POINTS_PER_BATCH + 1, e)

        return results

    #: Consecutive pollChanges failures tolerated before the Watch is given
    #: up. One covers a blip; more than that and the subscription is gone and
    #: every value is frozen, which is far worse than polling slowly.
    WATCH_FAILURES_BEFORE_GIVING_UP = 2

    def _watch_poll_changes(self) -> dict[str, dict]:
        if not self._watch_uri:
            return {}

        try:
            root = self._post_url(f"{self._watch_uri}pollChanges/", '<obj/>')
            results = {}
            values_list = root.find(f".//{{{OBIX_NS}}}list[@name='values']")
            if values_list is None:
                values_list = root.find(f".//{{{OBIX_NS}}}list")
            if values_list is not None:
                for child in values_list:
                    parsed = self._parse_watch_element(child)
                    if parsed:
                        results[parsed["path"]] = parsed
            self._watch_consecutive_failures = 0
            return results
        except (ObixError, requests.RequestException) as e:
            self._watch_consecutive_failures += 1
            logger.warning(
                "Watch.pollChanges failed (%d in a row): %s",
                self._watch_consecutive_failures, e,
            )
            # Not a string match on the message. A station whose Watch has
            # gone reported nothing but the request path as the error
            # display, which names no cause — so the old check for the words
            # "not found" or "expired" never fired, the Watch was never given
            # up, and every point kept the value it held when it died.
            said_so = (
                "not found" in str(e).lower() or "expired" in str(e).lower()
            )
            if said_so or (
                self._watch_consecutive_failures
                >= self.WATCH_FAILURES_BEFORE_GIVING_UP
            ):
                logger.warning(
                    "Giving up the Watch after %d failure(s) — falling back "
                    "to reading points directly, which is slower but moves",
                    self._watch_consecutive_failures,
                )
                self._watch_uri = None
                self._watch_points.clear()
                self._watch_consecutive_failures = 0
            return {}

    def _watch_poll_refresh(self) -> dict[str, dict]:
        if not self._watch_uri:
            return {}

        try:
            root = self._post_url(f"{self._watch_uri}pollRefresh/", '<obj/>')
            results = {}
            values_list = root.find(f".//{{{OBIX_NS}}}list[@name='values']")
            if values_list is None:
                values_list = root.find(f".//{{{OBIX_NS}}}list")
            if values_list is not None:
                for child in values_list:
                    parsed = self._parse_watch_element(child)
                    if parsed:
                        results[parsed["path"]] = parsed
            return results
        except (ObixError, requests.RequestException) as e:
            logger.warning("Watch.pollRefresh failed: %s", e)
            return {}

    def _watch_delete(self) -> None:
        if not self._watch_uri:
            return
        try:
            self._post_url(f"{self._watch_uri}delete/", '<obj/>')
            logger.debug("Watch deleted")
        except (ObixError, requests.RequestException):
            pass
        self._watch_uri = None
        self._watch_points.clear()

    def _parse_watch_element(self, elem: ET.Element) -> Optional[dict]:
        """Parse one element of a Watch values list.

        Niagara returns an <err> element for every URI its Watch service
        cannot resolve, mixed into the same list as real values. Those carry
        no val attribute, so they must be rejected here — counting them as
        values makes a completely failed Watch look like a working one.

        The href Niagara returns matches the path we subscribed with, so it
        is used as the key unchanged.
        """
        tag = elem.tag.replace(f"{{{OBIX_NS}}}", "")
        href = elem.get("href", "")
        if not href:
            return None

        if tag == "err":
            self._watch_rejected += 1
            logger.debug(
                "Watch rejected %s: %s",
                href, elem.get("is") or elem.get("display", "unknown error"),
            )
            return None

        if tag not in WATCH_VALUE_TAGS:
            return None

        val = elem.get("val")
        if val is None:
            return None

        return {
            "path": self._stored_path(href),
            "value": val,
            "status": elem.get("status", "ok"),
        }

    # -- Batch reads ---------------------------------------------------

    def batch_read(self, paths: list[str]) -> dict[str, dict]:
        if not paths:
            return {}

        results = {}
        for i in range(0, len(paths), WATCH_POINTS_PER_BATCH):
            batch = paths[i:i + WATCH_POINTS_PER_BATCH]
            uri_elements = "".join(
                f'<uri is="obix:Read" val="{p}"/>' for p in batch
            )
            body = f'<obj is="obix:BatchIn"><list>{uri_elements}</list></obj>'

            try:
                root = self._post("/batch/", body)
                batch_list = root.find(f".//{{{OBIX_NS}}}list")
                if batch_list is None:
                    for idx, child in enumerate(root):
                        if idx < len(batch):
                            parsed = self._parse_watch_element(child)
                            if parsed:
                                results[parsed["path"]] = parsed
                            else:
                                child_tag = child.tag.replace(f"{{{OBIX_NS}}}", "")
                                if child_tag in ("real", "bool", "int", "str", "enum"):
                                    results[batch[idx]] = {
                                        "path": batch[idx],
                                        "value": child.get("val"),
                                        "status": child.get("status", "ok"),
                                    }
                else:
                    for idx, child in enumerate(batch_list):
                        parsed = self._parse_watch_element(child)
                        if parsed:
                            results[parsed["path"]] = parsed
                        elif idx < len(batch):
                            child_tag = child.tag.replace(f"{{{OBIX_NS}}}", "")
                            if child_tag in ("real", "bool", "int", "str", "enum"):
                                results[batch[idx]] = {
                                    "path": batch[idx],
                                    "value": child.get("val"),
                                    "status": child.get("status", "ok"),
                                }
            except (ObixError, requests.RequestException) as e:
                logger.warning("Batch read failed for chunk %d: %s", i // WATCH_POINTS_PER_BATCH + 1, e)

        return results

    # -- Discovery -----------------------------------------------------

    def discover_points(self, path_filter: str = "") -> list[NiagaraPoint]:
        points = []
        self._history_links = {}
        self._truncated_at = []
        start_path = "/config/"
        if path_filter:
            start_path = path_filter if path_filter.startswith("/") else f"/{path_filter}"
            if not start_path.endswith("/"):
                start_path += "/"
        try:
            self._walk_tree(start_path, points, depth=0,
                            max_depth=MAX_DISCOVERY_DEPTH)
        except ObixError as e:
            logger.error("Discovery error at %s: %s", start_path, e)
        except requests.RequestException as e:
            logger.error("HTTP error during discovery: %s", e)
        logger.info(
            "Discovered %d points, %d with a trend log",
            len(points), len(self._history_links),
        )
        # Never let this be silent again. A station re-created its main
        # incoming meter as a proxy inside a proxy, one level past the old
        # limit, and the meter simply did not exist as far as the bridge was
        # concerned — through three rescans, with nothing in the log and the
        # absence blamed on the station's export.
        if self._truncated_at:
            logger.warning(
                "Stopped descending at depth %d in %d place(s), so there "
                "may be points below these that are not here: %s",
                MAX_DISCOVERY_DEPTH, len(self._truncated_at),
                ", ".join(self._truncated_at[:5]),
            )
        return points

    def _walk_tree(
        self, path: str, points: list[NiagaraPoint], depth: int, max_depth: int
    ) -> None:
        if depth > max_depth:
            self._truncated_at.append(path)
            return
        try:
            root = self._get(path)
        except (ObixError, requests.RequestException) as e:
            logger.debug("Skipping %s: %s", path, e)
            return

        value_tags = ("real", "bool", "int", "str", "enum", "abstime", "reltime")
        children_by_name: dict[str, tuple[ET.Element, str]] = {}
        refs: list[tuple[str, str]] = []

        for child in root:
            tag = child.tag.replace(f"{{{OBIX_NS}}}", "")
            href = child.get("href", "")
            name = child.get("name", "")

            if tag in ("ref", "list"):
                child_path = self._resolve_href(path, href)
                if child_path:
                    refs.append((child_path, name))
            elif tag in value_tags:
                children_by_name[name] = (child, tag)

        contract = root.get("is") or ""
        facets = ""
        child_names = set()
        for child in root:
            name_attr = child.get("name") or ""
            child_names.add(name_attr)
            if name_attr == "facets":
                facets = child.get("val", "") or ""

        # Niagara hangs history extensions off a point as child folders
        # (BooleanCov, NumericInterval and friends). Their contents are
        # logging configuration — capacity, interval, fullPolicy, timeZone —
        # not building values, and they outnumbered the real points on this
        # station 6:1. A folder carrying historyConfig or historyName is one
        # of those, whatever it is named.
        if child_names & {"historyConfig", "historyName"}:
            # Its contents are not points, but the historyName on it is the
            # station's own statement of which history belongs to the parent
            # point. That is the one thing worth keeping from in here, and
            # discarding it is why trends never reached Home Assistant.
            link = histories.find_history_links(path, root)
            if link is not None:
                self._history_links[link.point] = link.history
            logger.debug("Skipping history extension at %s", path)
            return

        if "out" in children_by_name:
            out_elem, out_tag = children_by_name["out"]
            parent_name = path.rstrip("/").split("/")[-1]
            if parent_name not in SKIP_POINT_NAMES:
                point = self._parse_point(out_elem, out_tag, path, parent_name)
                if point:
                    point.path = path
                    point.name = parent_name
                    point.precision = _precision_from_facets(facets)
                    low, high = _range_from_facets(facets)
                    if point.minimum is None:
                        point.minimum = low
                    if point.maximum is None:
                        point.maximum = high
                    point.writable = _is_writable(contract, out_elem)
                    points.append(point)
        else:
            for name, (child, tag) in children_by_name.items():
                point = self._parse_point(child, tag, path, name)
                if point:
                    points.append(point)

        for child_path, ref_name in refs:
            if ref_name in SKIP_POINT_NAMES:
                continue
            self._walk_tree(child_path, points, depth + 1, max_depth)

    def _parse_point(
        self, elem: ET.Element, tag: str, parent_path: str, name: str,
    ) -> Optional[NiagaraPoint]:
        if not name:
            return None

        if name in SKIP_POINT_NAMES:
            return None
        if name.startswith(("pslot:", "slot:", "n:")):
            return None

        href = elem.get("href", "")
        full_path = self._resolve_href(parent_path, href) or f"{parent_path}{name}"

        type_map = {
            "real": "numeric",
            "bool": "boolean",
            "int": "integer",
            "str": "string",
            "enum": "enum",
            "abstime": "datetime",
            "reltime": "duration",
        }

        val = elem.get("val")
        display = elem.get("display", "")
        status = _status_from_display(display) or elem.get("status") or "ok"
        raw_unit = elem.get("unit")
        unit = _normalize_unit(raw_unit) if raw_unit else None
        writable = elem.get("writable", "false") == "true"

        enum_range = []
        if tag == "enum":
            range_attr = elem.get("range")
            if range_attr:
                enum_range = self._fetch_enum_range(range_attr)

        return NiagaraPoint(
            path=full_path,
            name=name,
            minimum=_float_or_none(elem.get("min")),
            maximum=_float_or_none(elem.get("max")),
            value=val,
            status=status,
            display=display,
            point_type=type_map.get(tag, "unknown"),
            unit=unit,
            writable=writable,
            enum_range=enum_range,
        )

    def _fetch_enum_range(self, range_href: str) -> list[str]:
        try:
            root = self._get(range_href)
            return [
                child.get("val", child.get("name", ""))
                for child in root
                if child.tag.replace(f"{{{OBIX_NS}}}", "") == "obj"
            ]
        except (ObixError, requests.RequestException):
            return []

    def _resolve_href(self, base: str, href: str) -> Optional[str]:
        if not href:
            return None
        if href.startswith("/"):
            return href
        if href.startswith("http"):
            return None
        return base.rstrip("/") + "/" + href.lstrip("./")

    # -- Point reading (single) ----------------------------------------

    def read_point(self, path: str) -> Optional[NiagaraPoint]:
        try:
            root = self._get(path)
        except (ObixError, requests.RequestException) as e:
            logger.warning("Failed to read %s: %s", path, e)
            return None

        tag = root.tag.replace(f"{{{OBIX_NS}}}", "")
        name = root.get("name", path.rstrip("/").split("/")[-1])
        contract = root.get("is") or ""

        if tag in ("real", "bool", "int", "str", "enum", "abstime", "reltime"):
            point = self._parse_point(
                root, tag, "/".join(path.split("/")[:-1]) + "/", name,
            )
            if point:
                # _parse_point derives a path from the element's href, falling
                # back to parent_path + name — which doubles the last segment
                # when the element carries no href. The path we were asked to
                # read is authoritative, exactly as in the "out" branch below.
                point.path = path
                point.writable = _is_writable(contract, root)
            return point

        out_elem = root.find(f".//{{{OBIX_NS}}}real[@name='out']")
        if out_elem is None:
            out_elem = root.find(f".//{{{OBIX_NS}}}bool[@name='out']")
        if out_elem is None:
            out_elem = root.find(f".//{{{OBIX_NS}}}enum[@name='out']")
        if out_elem is None:
            out_elem = root.find(f".//{{{OBIX_NS}}}int[@name='out']")
        if out_elem is None:
            out_elem = root.find(f".//{{{OBIX_NS}}}str[@name='out']")

        if out_elem is not None:
            out_tag = out_elem.tag.replace(f"{{{OBIX_NS}}}", "")
            point = self._parse_point(out_elem, out_tag, path, name)
            if point:
                point.path = path
                point.writable = _is_writable(contract, out_elem)
            return point

        return None

    def read_point_value(self, path: str) -> Optional[str]:
        point = self.read_point(path)
        return point.value if point else None

    # -- Writing -------------------------------------------------------
    #
    # New in this fork; upstream is read-only by decision. The protocol
    # shapes come from the oBIX driver guide shipped in
    # $niagara_home/modules/docObix-doc.jar, obixDriver-ObixExport:
    #
    #   "While many Framework points allow oBIX clients to write a value to
    #    them (each action appears as an op), an ObixExport defines a link to
    #    the input property of a specific Framework point, at a particular
    #    control level."
    #
    # Two things follow. A value write is a PUT to the point. `auto` and
    # `override` are ordinary oBIX operations, invoked with a POST, because a
    # writable point's actions are exposed as ops — which is what makes
    # release reachable from a client at all.
    #
    # And the priority level is NOT part of any request here. It is fixed on
    # the export descriptor in the station, chosen by whoever engineered it.
    # That is deliberate and is the safety property this whole design rests
    # on: Home Assistant supplies a value and cannot ask for a level, so it
    # cannot ask for level 1. Do not add a level argument to these methods.

    def _put(self, path: str, body: str) -> ET.Element:
        url = f"{self._base_url}{path}"
        resp = self._session.put(url, data=body, timeout=30)
        resp.raise_for_status()
        root = self._parse(resp.text)
        return root

    def point_ops(self, path: str) -> dict[str, str]:
        """The operations a point advertises: op name -> path to POST to.

        This is the question the whole write path turns on. If `auto` is not
        here, this station cannot release what it holds from a client, and
        `/api/write/probe` says so instead of a write failing later at a
        point someone has already held.
        """
        try:
            root = self._get(path)
        except (ObixError, requests.RequestException) as e:
            logger.debug("Could not read ops for %s: %s", path, e)
            return {}
        ops: dict[str, str] = {}
        for elem in root.findall(f"./{{{OBIX_NS}}}op"):
            name = elem.get("name") or ""
            href = elem.get("href") or ""
            if name and href:
                ops[name] = self._resolve_op_href(path, href)
        return ops

    def write_point(self, path: str, tag: str, val: str) -> bool:
        """PUT a typed value to a point.

        `tag` is the oBIX element name and must match the point's type —
        `real`, `int`, `bool`, `enum`. It comes from writer.encode() rather
        than from the Python value, because inferring it is how a setpoint
        gets written as a string.

        True means the station accepted the request. It does NOT mean the
        value reached the output: when the station is driving the point from a
        higher level, an accepted write correctly changes nothing. Re-read and
        use writer.classify_readback() to tell those apart.
        """
        body = f'<{tag} val="{_xml_attr(val)}"/>'
        try:
            self._put(path, body)
            return True
        except (ObixError, requests.RequestException) as e:
            logger.warning("Write to %s failed: %s", path, e)
            return False

    def invoke_op(self, path: str, op: str, body: str = "<obj/>") -> bool:
        """POST to one of the point's advertised operations."""
        ops = self.point_ops(path)
        href = ops.get(op)
        if not href:
            logger.warning(
                "%s does not advertise an %r operation (it advertises: %s)",
                path, op, ", ".join(sorted(ops)) or "none",
            )
            return False
        try:
            self._post(href, body)
            return True
        except (ObixError, requests.RequestException) as e:
            logger.warning("Invoking %s on %s failed: %s", op, path, e)
            return False

    def release_point(self, path: str) -> bool:
        """Release the level this client holds, by invoking the point's `auto`.

        Niagara clears an override when it times out or when an `auto` action
        is issued at that level. `auto` takes no argument.
        """
        return self.invoke_op(path, "auto")

    def override_point(self, path: str, tag: str, val: str, duration: str) -> bool:
        """Write a hold that Niagara expires by itself.

        The preferred way to write anything: `BOverride` carries a duration
        and the station releases the level when it lapses, so a hold survives
        Home Assistant being restarted, upgraded or disconnected without
        needing a dead-man timer here.

        `duration` is an ISO-8601 duration, e.g. "PT30M".

        The body shape — an obix:obj carrying named `value` and `duration`
        children — is written from the action's parameter struct
        (BNumericOverride: value + duration) and is the one thing in this
        module not yet confirmed against a station. docs/BENCH-RELEASE-TEST.md
        is the half hour that confirms it; correct it there first.
        """
        body = (
            "<obj>"
            f'<{tag} name="value" val="{_xml_attr(val)}"/>'
            f'<reltime name="duration" val="{_xml_attr(duration)}"/>'
            "</obj>"
        )
        return self.invoke_op(path, "override", body)

    def read_priority_array(self, path: str) -> dict:
        """What each priority input currently holds, and which one is winning.

        The effective level is derived here by the same priority scan Niagara
        does — the lowest-numbered input that is not null — rather than read
        from a status attribute, because the status attribute is empty on
        these stations (the same reason upstream parses status out of the
        display string).
        """
        result: dict = {"inputs": {}, "active_level": None, "fallback": None}
        try:
            root = self._get(path)
        except (ObixError, requests.RequestException) as e:
            logger.debug("Could not read the priority array of %s: %s", path, e)
            return result

        for elem in root:
            name = elem.get("name") or ""
            if not (name.startswith("in") and name[2:].isdigit()):
                if name == "fallback":
                    result["fallback"] = elem.get("val")
                continue
            level = int(name[2:])
            if not 1 <= level <= 16:
                continue
            is_null = elem.get("null") == "true" or elem.get("val") is None
            result["inputs"][level] = None if is_null else elem.get("val")

        for level in sorted(result["inputs"]):
            if result["inputs"][level] is not None:
                result["active_level"] = level
                break
        return result

    def probe_writability(self, path: str) -> dict:
        """Per point: can this be written, and if not, why not.

        The first useful thing to build on any path, and the thing whose
        absence let upstream conclude that nothing on a 2,801-point station
        was writable. Nothing had been exported for writing — which this
        reports as "no export descriptor reserves an input", rather than as a
        read-only point.
        """
        point = self.read_point(path)
        ops = self.point_ops(path)
        priority = self.read_priority_array(path)
        return {
            "path": path,
            "exists": point is not None,
            "name": getattr(point, "name", ""),
            "point_type": getattr(point, "point_type", "unknown"),
            "writable": bool(getattr(point, "writable", False)),
            "value": getattr(point, "value", None),
            "status": getattr(point, "status", None),
            "enum_range": list(getattr(point, "enum_range", []) or []),
            "ops": sorted(ops),
            "can_release": "auto" in ops,
            "can_override": "override" in ops,
            "priority": priority,
        }

    # -- Polling (Watch-based or legacy) -------------------------------

    def setup_watch(self, points: list[NiagaraPoint], poll_interval: int = 30) -> bool:
        if not self._has_watch_service:
            logger.info("Watch service not available — using legacy polling")
            return False

        self._watch_delete()

        if not self._create_watch(poll_interval):
            return False

        paths = [pt.path for pt in points]
        self._watch_rejected = 0
        initial = self._watch_add(paths)
        rejected = self._watch_rejected

        if paths and rejected:
            logger.warning(
                "Watch rejected %d of %d points (station returned BadUriErr or "
                "similar) — %d usable values",
                rejected, len(paths), len(initial),
            )

        if paths and (not initial or rejected >= len(paths) * WATCH_REJECT_THRESHOLD):
            logger.warning(
                "Watch unusable for this station (%d/%d rejected) — "
                "falling back to legacy polling",
                rejected, len(paths),
            )
            self._watch_delete()
            return False

        for pt in points:
            data = initial.get(pt.path)
            if data:
                pt.value = data["value"]
                pt.status = data.get("status", "ok")

        logger.info(
            "Watch active: %d points subscribed, %d initial values",
            len(self._watch_points), len(initial),
        )
        return True

    def poll_points(
        self, points: list[NiagaraPoint], max_workers: int = 5,
    ) -> list[NiagaraPoint]:
        if not points:
            return []

        if self._watch_uri:
            return self._poll_via_watch(points)

        return self._poll_via_legacy(points, max_workers)

    def _poll_via_watch(self, points: list[NiagaraPoint]) -> list[NiagaraPoint]:
        current_paths = {pt.path for pt in points}
        new_paths = current_paths - self._watch_points
        removed_paths = self._watch_points - current_paths

        if new_paths:
            self._watch_add(list(new_paths))
        if removed_paths:
            self._watch_remove(list(removed_paths))

        changes = self._watch_poll_changes()

        if changes is None:
            logger.error("Watch poll returned None — marking connection lost")
            self._connected = False
            return points

        for pt in points:
            data = changes.get(pt.path)
            if data:
                pt.value = data["value"]
                pt.status = data.get("status", "ok")

        return points

    def _watch_remove(self, paths: list[str]) -> None:
        if not self._watch_uri or not paths:
            return
        uri_elements = "".join(
            f'<uri val="{self._obix_href(p)}"/>' for p in paths
        )
        body = f'<obj is="obix:WatchIn"><list name="hrefs">{uri_elements}</list></obj>'
        try:
            self._post_url(f"{self._watch_uri}remove/", body)
            self._watch_points -= set(paths)
        except (ObixError, requests.RequestException) as e:
            logger.debug("Watch.remove failed: %s", e)

    def _poll_via_legacy(
        self, points: list[NiagaraPoint], max_workers: int,
    ) -> list[NiagaraPoint]:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        results: dict[str, NiagaraPoint] = {}
        fail_count = 0

        def _read_one(pt: NiagaraPoint) -> tuple[str, NiagaraPoint, bool]:
            try:
                refreshed = self.read_point(pt.path)
                if refreshed:
                    # The path we polled is the identity of this point. A
                    # refreshed copy must never redefine it, or the next cycle
                    # polls a path that does not exist and fails permanently.
                    refreshed.path = pt.path
                    return pt.path, refreshed, True
            except Exception as e:
                logger.debug("Poll error for %s: %s", pt.path, e)
            pt.status = "fault"
            return pt.path, pt, False

        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {pool.submit(_read_one, pt): pt for pt in points}
            for future in as_completed(futures):
                try:
                    path, point, ok = future.result()
                    results[path] = point
                    if not ok:
                        fail_count += 1
                except Exception:
                    pt = futures[future]
                    pt.status = "fault"
                    results[pt.path] = pt
                    fail_count += 1

        if fail_count == len(points):
            self._consecutive_full_failures += 1
            if self._consecutive_full_failures >= 3:
                logger.error("All %d point reads failed %d times in a row — marking connection lost", len(points), self._consecutive_full_failures)
                self._connected = False
                self._consecutive_full_failures = 0
            else:
                logger.warning("All %d point reads failed (attempt %d/3 before reconnect)", len(points), self._consecutive_full_failures)
        else:
            self._consecutive_full_failures = 0
            if fail_count > 0:
                logger.warning("Poll: %d of %d reads failed", fail_count, len(points))

        return [results[pt.path] for pt in points if pt.path in results]

    # -- Lifecycle -----------------------------------------------------

    def disconnect(self) -> None:
        """Drop the connection state and the Watch, keeping the session.

        This is what a rescan needs: rediscovery is driven by `connected`
        going false, and the loop in main.py used to do that by assigning to
        `connected` -- which is a read-only property, so every rescan raised
        AttributeError and killed the process. s6 restarted it, which meant
        `close` never ran and the Watch (up to 1,800 subscriptions) was left
        orphaned on the station until its lease lapsed.

        Deleting the Watch here rather than only in `close` is the other half
        of that fix: a rescan builds a new one, and the station should not be
        holding two.
        """
        self._watch_delete()
        self._connected = False

    def close(self) -> None:
        self._watch_delete()
        self._session.close()
        self._connected = False
