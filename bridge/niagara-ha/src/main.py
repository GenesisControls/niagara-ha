"""Niagara BMS Bridge — main entry point.

Reads add-on options, connects to Niagara via oBIX, discovers points,
and polls values on a loop. Values are served to the HA integration
via the web API. MQTT publishing is optional (legacy support).
"""

import json
import logging
import os
import signal
import sys
import time
from pathlib import Path

import alarms as alarm_lib
import write_queue
import write_service
import writer
from obix_client import ObixClient, ObixError
from rescan import take_request as take_rescan_request
from validation import (
    load_observations,
    monotonic_paths,
    record_observation,
    save_observations,
)
from device_templates import load_device_types, load_templates
from point_manager import (
    DEVICE_FOLDERS_FILE,
    POINTS_DIR,
    POINTS_FILE,
    filter_enabled,
    load_auto_enable_rules,
    load_device_folders,
    load_point_selections,
    save_point_selections,
)

OPTIONS_PATH = Path("/data/options.json")
VALUES_FILE = POINTS_DIR / "values.json"
# The alarm console, refreshed each poll, and a one-off report of what the
# station exposes for alarming, refreshed on each connect. The web process
# is separate from this one, so a file is how the two meet.
ALARMS_FILE = POINTS_DIR / "alarms.json"
ALARM_PROBE_FILE = POINTS_DIR / "alarms_probe.json"
ALARM_LIMIT = 200
# The station's trend catalogue and the point-to-history links it declares,
# both written on connect. Discovery is the only time the history
# extensions are read, so this is the only moment the links exist.
HISTORY_CATALOGUE_FILE = POINTS_DIR / "histories_catalogue.json"
HISTORY_PROBE_FILE = POINTS_DIR / "histories_probe.json"
RECONNECT_DELAY = 10
MAX_RECONNECT_DELAY = 300

# Set from config.yaml at image build time (see Dockerfile).
VERSION = os.environ.get("NIAGARA_HA_VERSION") or "unknown"


def load_options() -> dict:
    if not OPTIONS_PATH.exists():
        logger.error("No options.json found at %s", OPTIONS_PATH)
        sys.exit(1)
    with open(OPTIONS_PATH, encoding="utf-8") as f:
        return json.load(f)


def setup_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


logger = logging.getLogger("niagara-ha")

_shutdown = False


def _signal_handler(signum, frame):
    global _shutdown
    _shutdown = True
    logger.info("Shutdown signal received")


def _get_file_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _try_load_mqtt(opts: dict):
    """Load MQTT publisher if configured (legacy/optional)."""
    mqtt_host = opts.get("mqtt_host", "")
    if not mqtt_host:
        return None
    try:
        from mqtt_publisher import MqttPublisher
        pub = MqttPublisher(
            host=mqtt_host,
            port=opts.get("mqtt_port") or int(os.environ.get("MQTT_PORT", "1883")),
            username=opts.get("mqtt_user") or os.environ.get("MQTT_USER", ""),
            password=opts.get("mqtt_password") or os.environ.get("MQTT_PASSWORD", ""),
            topic_prefix=opts.get("mqtt_topic_prefix", "niagara"),
        )
        if pub.connect():
            logger.info("MQTT publisher connected (legacy mode)")
            return pub
        else:
            logger.warning("MQTT configured but connection failed — running without MQTT")
    except ImportError:
        logger.info("MQTT publisher not available — running in native mode")
    return None


def main() -> None:
    global _shutdown

    signal.signal(signal.SIGTERM, _signal_handler)
    signal.signal(signal.SIGINT, _signal_handler)

    opts = load_options()
    setup_logging(opts.get("log_level", "info"))

    logger.info("Niagara BMS Bridge v%s starting", VERSION)
    logger.info("Target: %s:%d (HTTPS=%s)", opts["niagara_host"], opts["niagara_port"], opts["use_https"])

    if not opts.get("niagara_host"):
        logger.error("niagara_host is required — configure the add-on and restart")
        sys.exit(1)

    obix = ObixClient(
        host=opts["niagara_host"],
        username=opts.get("niagara_user", ""),
        password=opts.get("niagara_password", ""),
        port=opts.get("niagara_port", 443),
        use_https=opts.get("use_https", True),
        verify_ssl=opts.get("verify_ssl", False),
    )

    mqtt_pub = _try_load_mqtt(opts)

    poll_interval = opts.get("poll_interval_seconds", 30)
    point_filter = opts.get("point_filter", "")
    device_name = opts.get("device_name", "Niagara BMS")
    poll_workers = opts.get("poll_workers", 5)
    device_depth = opts.get("device_depth", 0)
    reconnect_delay = RECONNECT_DELAY

    active_points: list = []
    all_points: dict = {}
    points_mtime = 0.0
    folders_mtime = 0.0
    discovered_count = 0
    last_values, seq = _load_values_cache()
    observations = load_observations()
    observation_paths: set[str] = set()
    last_statuses: dict[str, str] = {}
    using_watch = False
    exported_stations: set[str] = set()
    if last_values:
        logger.info("Loaded %d cached point values from previous session", len(last_values))

    while not _shutdown:
        # A rescan asked for from the web UI. Dropping the connection is
        # what makes the loop below rediscover, which is the same path a
        # reconnect takes, so there is only one discovery routine.
        if take_rescan_request():
            logger.info("Rescan requested — rediscovering points")
            obix.disconnect()

        if not obix.connected:
            logger.info("Connecting to Niagara oBIX...")
            if obix.test_connection():
                reconnect_delay = RECONNECT_DELAY
                logger.info("Discovering points (filter=%s)...", point_filter or "(none)")
                discovered_points = obix.discover_points(point_filter)
                discovered_count = len(discovered_points)
                logger.info("Found %d points", discovered_count)

                existing_selections = load_point_selections()
                config_patterns = opts.get("auto_enable_patterns", [])
                file_patterns = load_auto_enable_rules()
                auto_patterns = list(dict.fromkeys(config_patterns + file_patterns))
                if auto_patterns:
                    logger.info("Auto-enable rules: %d patterns active", len(auto_patterns))
                device_folders = load_device_folders()
                selections = save_point_selections(discovered_points, existing_selections, auto_patterns, device_depth, device_folders)
                points_mtime = _get_file_mtime(POINTS_FILE)
                folders_mtime = _get_file_mtime(DEVICE_FOLDERS_FILE)
                all_points = {pt.path: pt for pt in discovered_points}
                active_points = filter_enabled(discovered_points, selections)
                exported_stations = {
                    station for station in (
                        alarm_lib.station_of_path(pt.path) for pt in active_points
                    ) if station
                }
                observation_paths = monotonic_paths(
                    load_templates(), load_device_types(),
                )
                logger.info(
                    "Active points: %d of %d (use the web UI to enable/disable)",
                    len(active_points), discovered_count,
                )

                del discovered_points, existing_selections

                if mqtt_pub:
                    from point_mapper import map_point
                    topic_prefix = opts.get("mqtt_topic_prefix", "niagara")
                    for pt in active_points:
                        mapped = map_point(pt, topic_prefix, device_name, selections.get(pt.path, {}).get("group", ""), "", device_depth, device_folders)
                        if mapped:
                            mqtt_pub.publish_discovery(mapped)

                del selections

                _write_alarm_probe(obix)
                _write_history_catalogue(obix)

                using_watch = obix.setup_watch(active_points, poll_interval)
                if using_watch:
                    captured = 0
                    now = time.time()
                    for pt in active_points:
                        if pt.value is not None:
                            last_values[pt.path] = {
                                "value": str(pt.value),
                                "status": pt.status or "ok",
                                "ts": now,
                            }
                            captured += 1
                    logger.info(
                        "Watch mode: initial values captured for %d of %d active points",
                        captured, len(active_points),
                    )
                else:
                    logger.info("Legacy polling mode: %d workers", poll_workers)
            else:
                logger.warning(
                    "Connection failed — retrying in %ds", reconnect_delay
                )
                _sleep_interruptible(reconnect_delay)
                reconnect_delay = min(reconnect_delay * 2, MAX_RECONNECT_DELAY)
                continue

        current_mtime = _get_file_mtime(POINTS_FILE)
        current_folders_mtime = _get_file_mtime(DEVICE_FOLDERS_FILE)
        if current_mtime > points_mtime or current_folders_mtime > folders_mtime:
            if current_mtime > points_mtime:
                logger.info("points.yaml changed — reloading selections")
            if current_folders_mtime > folders_mtime:
                logger.info("device_folders.yaml changed — reloading device grouping")
            points_mtime = current_mtime
            folders_mtime = current_folders_mtime
            selections = load_point_selections()
            device_folders = load_device_folders()
            enabled_paths = {p for p, e in selections.items() if e.get("enabled", False)}
            active_points = [all_points[p] for p in enabled_paths if p in all_points]
            exported_stations = {
                station for station in (
                    alarm_lib.station_of_path(pt.path) for pt in active_points
                ) if station
            }
            del selections
            last_statuses.clear()
            if using_watch:
                using_watch = obix.setup_watch(active_points, poll_interval)
            observation_paths = monotonic_paths(
                load_templates(), load_device_types(),
            )
            logger.info("Reloaded: %d active points", len(active_points))

        updated = obix.poll_points(active_points, max_workers=poll_workers)
        active_points = updated

        now = time.time()
        changed = 0
        failed = 0
        # Each reading carries the cycle it last changed in, so the
        # integration can ask for "everything since 412" and be sent the
        # dozen points that moved instead of all 1,800 every time.
        seq += 1
        for pt in updated:
            entry = last_values.get(pt.path)
            if pt.value is not None:
                val_str = str(pt.value)
                moved = entry is None or entry.get("value") != val_str
                if moved:
                    changed += 1
                last_values[pt.path] = {
                    "value": val_str,
                    "status": pt.status or "ok",
                    "ts": now,
                    # Freshness changes every cycle; the sequence only moves
                    # when the reading or its status does. Bumping it on
                    # every poll would make every delta a full snapshot.
                    "seq": seq if (
                        moved
                        or entry is None
                        or entry.get("status") != (pt.status or "ok")
                    ) else entry.get("seq", seq),
                }
            else:
                # Read failed. Keep the last good value but mark it faulted and
                # leave its timestamp alone, so its age grows and consumers can
                # tell a frozen reading from a fresh one.
                failed += 1
                if entry is not None:
                    if entry.get("status") != "fault":
                        entry["seq"] = seq
                    entry["status"] = "fault"

        _prune_values_cache(last_values, {pt.path for pt in active_points})

        # A cumulative total cannot be judged from one reading, so track the
        # running maximum and count decreases for slots declaring monotonic.
        if observation_paths:
            for pt in updated:
                if pt.value is not None and pt.path in observation_paths:
                    record_observation(observations, pt.path, pt.value, now)
            save_observations(observations)

        logger.debug(
            "Poll: %d changed, %d failed, %d total", changed, failed, len(updated),
        )
        _write_values_cache(last_values, seq)
        _poll_alarms(obix, now, exported_stations)

        if mqtt_pub:
            if not obix.connected:
                mqtt_pub.publish_availability(False)
            else:
                mqtt_pub.publish_availability(True)

        if not obix.connected:
            continue

        _serve_writes_while_idle(obix, poll_interval)

    logger.info("Shutting down...")
    if mqtt_pub:
        mqtt_pub.disconnect()
    obix.close()


def _write_json(path: Path, payload: dict) -> None:
    """Write a cache file atomically, so a reader never sees half of one."""
    try:
        POINTS_DIR.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        tmp.replace(path)
    except OSError as e:
        logger.debug("Failed to write %s: %s", path.name, e)


def _write_alarm_probe(obix: ObixClient) -> None:
    """Record what the station exposes for alarming, once per connection.

    Run here rather than per poll because it costs an extra request and its
    answer only changes when the station's oBIX export or the oBIX user's
    permissions change — both of which need a reconnect to take effect
    anyway. A rescan drops the connection, so the UI already has a way to
    refresh it.
    """
    try:
        report = obix.probe_alarms()
    except Exception as e:  # noqa: BLE001 - diagnostics must never stop the poll
        logger.warning("Alarm probe failed: %s", e)
        report = {"error": f"the probe itself failed: {e}"}
    report["checked_at"] = time.time()
    _write_json(ALARM_PROBE_FILE, report)

    if report.get("error"):
        logger.info("Alarms unavailable: %s", report["error"])
    else:
        logger.info(
            "Alarm console reachable: %d record(s) on the first read",
            report.get("record_count", 0),
        )


def _write_history_catalogue(obix: ObixClient) -> None:
    """Record the station's trend logs and their links to points.

    Written on connect rather than per poll. The catalogue only changes when
    somebody adds a history in Workbench, which needs a rescan to be noticed
    anyway, and listing four thousand trends is not work to repeat every
    thirty seconds.
    """
    try:
        report = obix.probe_histories()
    except Exception as e:  # noqa: BLE001 - diagnostics must never stop the poll
        logger.warning("History probe failed: %s", e)
        report = {"error": f"the probe itself failed: {e}"}
    report["checked_at"] = time.time()
    _write_json(HISTORY_PROBE_FILE, report)

    if report.get("error"):
        logger.info("Trend logs unavailable: %s", report["error"])
        _write_json(HISTORY_CATALOGUE_FILE, {
            "checked_at": report["checked_at"],
            "histories": [],
            "links": obix.history_links,
            "error": report["error"],
        })
        return

    try:
        catalogue = obix.discover_histories()
    except Exception as e:  # noqa: BLE001
        logger.warning("Listing histories failed: %s", e)
        catalogue = []

    links = obix.history_links
    _write_json(HISTORY_CATALOGUE_FILE, {
        "checked_at": report["checked_at"],
        "histories": [m.to_dict() for m in catalogue],
        "links": links,
        "error": None,
    })
    logger.info(
        "Trend logs: %d on the station, %d linked to a discovered point",
        len(catalogue), len(links),
    )


def _poll_alarms(obix: ObixClient, now: float, stations: set[str]) -> None:
    """Refresh the cached alarm console.

    Failure is reported in the file rather than raised. An unreachable alarm
    service must not stop the point poll — the points are what most of the
    dashboard is built from, and losing them because the alarm query timed
    out would be a poor trade.
    """
    if not obix.alarm_subject:
        return
    try:
        records = obix.query_alarms(ALARM_LIMIT)
    except Exception as e:  # noqa: BLE001
        logger.warning("Alarm poll failed: %s", e)
        _write_json(ALARMS_FILE, {"ts": now, "error": str(e), "records": []})
        return

    # A Supervisor's console covers every station attached to it, which on
    # a shared property includes plant belonging to someone else. Keep only
    # the stations this bridge has enabled points for.
    records, dropped = alarm_lib.filter_to_stations(records, stations)
    summary = alarm_lib.summarise(records)
    _write_json(ALARMS_FILE, {
        "ts": now,
        "records": [r.to_dict() for r in records],
        "summary": summary,
        "truncated": len(records) >= ALARM_LIMIT,
        "other_stations": dropped,
    })
    if dropped:
        logger.debug(
            "Alarms: %d active, %d unacked (%d from stations with no enabled "
            "points: %s)",
            summary["active"], summary["unacked"], sum(dropped.values()),
            ", ".join(sorted(dropped)),
        )
    else:
        logger.debug(
            "Alarms: %d active, %d unacked",
            summary["active"], summary["unacked"],
        )


def unwrap_values(raw) -> tuple[dict, int]:
    """Read either shape of the value cache. Returns (values, seq).

    Three formats have existed: a flat {path: value}, the same with
    timestamped entries, and the current envelope carrying a sequence.
    Tolerating all three means a downgrade, or a reader that starts before
    the first write of a new version, does not see an empty station.
    """
    if not isinstance(raw, dict):
        return {}, 0

    seq = 0
    if "values" in raw and isinstance(raw.get("values"), dict):
        seq = int(raw.get("seq") or 0)
        raw = raw["values"]

    out: dict[str, dict] = {}
    for path, entry in raw.items():
        if isinstance(entry, dict) and "value" in entry:
            out[path] = entry
        else:
            # Migrated entries get ts 0.0 so they read as stale until
            # genuinely polled, rather than claiming to be fresh.
            out[path] = {"value": entry, "status": "unknown", "ts": 0.0}
    return out, seq


def _load_values_cache() -> tuple[dict[str, dict], int]:
    """Load the value cache and the sequence it had reached."""
    try:
        if not VALUES_FILE.exists():
            return {}, 0
        with open(VALUES_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logger.debug("Failed to read values cache: %s", e)
        return {}, 0

    values, seq = unwrap_values(raw)
    migrated = sum(1 for e in values.values() if e.get("status") == "unknown"
                   and e.get("ts") == 0.0)
    if migrated:
        logger.info("Upgraded %d cached values to the timestamped format", migrated)
    return values, seq


def _prune_values_cache(values: dict[str, dict], active_paths: set[str]) -> int:
    """Drop cached values for points that are no longer enabled.

    Without this the cache grows without bound: disabled points, renamed
    paths and points from earlier bugs all linger forever and are served to
    the integration as if current.
    """
    stale = [p for p in values if p not in active_paths]
    for path in stale:
        del values[path]
    if stale:
        logger.info("Pruned %d cached values no longer enabled", len(stale))
    return len(stale)


def _write_values_cache(values: dict[str, dict], seq: int) -> None:
    """Persist the cache with the sequence readers compare against."""
    _write_json(VALUES_FILE, {"seq": seq, "values": values})


def _sleep_interruptible(seconds: int) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end and not _shutdown:
        time.sleep(1)


#: Every write the bridge sends, or refuses to send. Append-only.
AUDIT_FILE = Path("/config/niagara-ha/writes.jsonl")
AUDIT = writer.WriteAudit(str(AUDIT_FILE))


def _serve_writes_while_idle(obix: ObixClient, seconds: int) -> None:
    """Idle between polls, carrying out queued writes as they arrive.

    This replaces a plain sleep at the end of the poll loop, and it is the
    only place writes are executed. Two reasons it lives here rather than in
    the web process, which is where the requests come from:

      * the loop owns the oBIX connection, so there is one writer per station,
        one audit log, and one opinion about what is held;
      * the loop already knows each point's value, which is what makes the
        read-back confirmation honest.

    Ticking every second means a write waits a second at worst rather than a
    poll interval, which on the default settings would be thirty.

    Writes are served only while connected: queueing them against a station
    we cannot reach would apply them late, and write_queue expires a request
    that sat too long rather than doing that.
    """
    end = time.monotonic() + seconds
    while True:
        if obix.connected:
            try:
                write_service.run_pending(obix, AUDIT)
            except Exception:
                # Never let a bad write stop the poll loop. The request itself
                # is already answered by run_pending's own guard.
                logger.exception("Serving queued writes failed")
        if time.monotonic() >= end or _shutdown:
            break
        time.sleep(1)

    try:
        write_queue.purge_stale()
        lapsed = write_queue.expire_held()
        if lapsed:
            logger.info(
                "%d override(s) lapsed and are no longer held: %s",
                len(lapsed), ", ".join(lapsed),
            )
    except Exception:
        logger.exception("Tidying the write queue failed")


if __name__ == "__main__":
    main()
