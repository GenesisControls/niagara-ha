"""A stand-in for the Niagara add-on, so real Home Assistant can be tested
against the write path without a station.

Why this exists. The contract question -- does Home Assistant accept these
entities? -- cannot be answered on the production instance, because there
every point arrives with allow_write false and no control entity is ever
created. The thing that needs verifying is precisely the thing production
will not produce.

So this serves the handful of endpoints the integration actually calls, with
a point list chosen to exercise every branch: a bounded setpoint and an
unbounded one, an integer, a boolean, an outlet, an enum with a range and an
enum without, a string that must produce no entity at all, and a point whose
facets carry the float32 sentinels that must not be read as a range.

Writes are applied to its own state and read back, so the round trip is real:
move a slider in Home Assistant and the value it reports afterwards came back
out of here. Nothing it does touches a building.

    python3 fake-addon.py            # listens on 0.0.0.0:8099
    python3 fake-addon.py 9000       # another port

Then add the Niagara BMS integration pointing at http://<this-host>:8099 .
Every request is logged, which is the record worth keeping: it shows what
Home Assistant asked for and what it sent back when you moved something.
"""

from __future__ import annotations

import json
import socket
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

STATION = "Station1"

#: Each entry is what /api/integration/points returns for that point, and
#: the comment says which branch of the integration it is there to exercise.
POINTS: list[dict] = [
    {   # number, slider, device_class temperature, step 0.1
        "path": f"/{STATION}/AHU1/SupplyAirSetpoint", "name": "SupplyAirSetpoint",
        "type": "numeric", "unit": "°C", "value": 14.0, "writable": True,
        "allow_write": True, "write_level": 14, "precision": 1,
        "minimum": 10.0, "maximum": 20.0, "group": f"{STATION}/AHU1",
    },
    {   # number, BOX: the station reports no range
        "path": f"/{STATION}/AHU1/DuctPressureSetpoint", "name": "DuctPressureSetpoint",
        "type": "numeric", "unit": "Pa", "value": 250.0, "writable": True,
        "allow_write": True, "write_level": 14, "precision": 0,
        "group": f"{STATION}/AHU1",
    },
    {   # number, BOX: float32 sentinels must be discarded, not offered
        "path": f"/{STATION}/AHU1/UnboundedSetpoint", "name": "UnboundedSetpoint",
        "type": "numeric", "unit": "°C", "value": 21.0, "writable": True,
        "allow_write": True, "write_level": 15,
        "minimum": -3.4028234663852886e38, "maximum": 3.4028234663852886e38,
        "group": f"{STATION}/AHU1",
    },
    {   # number, integer: step 1 whatever the precision says
        "path": f"/{STATION}/AHU1/FanSpeedCommand", "name": "FanSpeedCommand",
        "type": "integer", "unit": "%", "value": 60, "writable": True,
        "allow_write": True, "write_level": 14, "precision": 2,
        "minimum": 0, "maximum": 100, "group": f"{STATION}/AHU1",
    },
    {   # switch
        "path": f"/{STATION}/AHU1/FanEnable", "name": "FanEnable",
        "type": "boolean", "value": "true", "writable": True,
        "allow_write": True, "write_level": 14, "group": f"{STATION}/AHU1",
    },
    {   # switch, device_class outlet
        "path": f"/{STATION}/L1/ReceptacleCircuit", "name": "ReceptacleCircuit",
        "type": "boolean", "value": "false", "writable": True,
        "allow_write": True, "write_level": 14, "group": f"{STATION}/L1",
    },
    {   # select
        "path": f"/{STATION}/AHU1/OccupancyCommand", "name": "OccupancyCommand",
        "type": "enum", "value": "Occupied", "writable": True,
        "allow_write": True, "write_level": 14,
        "enum_range": ["Occupied", "Unoccupied", "Standby"],
        "group": f"{STATION}/AHU1",
    },
    {   # NO select: a writable enum with no range should be skipped, loudly
        "path": f"/{STATION}/AHU1/ModeCommand", "name": "ModeCommand",
        "type": "enum", "value": "Heating", "writable": True,
        "allow_write": True, "write_level": 14, "enum_range": [],
        "group": f"{STATION}/AHU1",
    },
    {   # NO control: writer.encode refuses the string type outright
        "path": f"/{STATION}/AHU1/StatusText", "name": "StatusText",
        "type": "string", "value": "Running", "writable": True,
        "allow_write": True, "write_level": 14, "group": f"{STATION}/AHU1",
    },
    {   # NO control: writable by the station, but nobody allowed it here
        "path": f"/{STATION}/AHU1/NotAllowedSetpoint", "name": "NotAllowedSetpoint",
        "type": "numeric", "unit": "°C", "value": 18.0, "writable": True,
        "allow_write": False, "group": f"{STATION}/AHU1",
    },
    {   # an ordinary reading, to show the read path is untouched
        "path": f"/{STATION}/AHU1/SupplyAirTemp", "name": "SupplyAirTemp",
        "type": "numeric", "unit": "°C", "value": 14.2, "writable": False,
        "allow_write": False, "precision": 1, "group": f"{STATION}/AHU1",
    },
]

#: path -> current value. Writes land here and are read back out of it.
STATE: dict[str, object] = {p["path"]: p["value"] for p in POINTS}
#: path -> what is being held, as /api/write/held reports it.
HELD: dict[str, dict] = {}
#: Every write, for the record.
JOURNAL: list[str] = []
LOCK = threading.Lock()

BY_PATH = {p["path"]: p for p in POINTS}


def stamp() -> str:
    return datetime.now().strftime("%H:%M:%S")


def coerce(point: dict, value):
    """Store a written value the way the point would report it back."""
    kind = point.get("type")
    if kind == "numeric":
        return float(value)
    if kind == "integer":
        return int(float(value))
    if kind == "boolean":
        return "true" if str(value).strip().lower() in {
            "true", "1", "on", "yes"} else "false"
    return str(value)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # -- plumbing ----------------------------------------------------------

    def send_json(self, payload, status: int = 200) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        # The default logs every poll, which buries the writes. Only the
        # interesting ones are printed, from the handlers below.
        return

    def note(self, text: str) -> None:
        line = f"[{stamp()}] {text}"
        JOURNAL.append(line)
        print(line, flush=True)

    # -- endpoints ---------------------------------------------------------

    def do_GET(self) -> None:
        path = urlparse(self.path).path

        if path == "/api/integration/points":
            self.note(f"GET points  ({len(POINTS)} points, "
                      f"{sum(1 for p in POINTS if p.get('allow_write'))} writable)")
            with LOCK:
                points = []
                for p in POINTS:
                    entry = dict(p)
                    entry["value"] = STATE[p["path"]]
                    points.append(entry)
            self.send_json({
                "points": points,
                "device_folders": [],
                "total": len(points),
                "enabled": len(points),
            })
            return

        if path == "/api/integration/values":
            # Deliberately no "seq" key: the integration reads that as an
            # add-on too old to serve change streams and falls back to
            # polling, which is the simplest correct behaviour here.
            with LOCK:
                values = {
                    p: {"value": v, "status": "ok", "age": 0}
                    for p, v in STATE.items()
                }
            self.send_json(values)
            return

        if path == "/api/write/held":
            with LOCK:
                self.send_json({"held": dict(HELD)})
            return

        if path == "/api/integration/alarms":
            # 404 is a supported answer: no alarm console, no alarm entities.
            self.send_json({"error": "no alarm console here"}, 404)
            return

        self.send_json({"error": f"not served by the stub: {path}"}, 404)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            self.send_json({"outcome": "failed", "message": "bad JSON"}, 400)
            return

        if path == "/api/write":
            self.handle_write(body)
            return

        if path == "/api/write/release":
            target = body.get("path", "")
            with LOCK:
                was_held = HELD.pop(target, None) is not None
            self.note(f"RELEASE     {target}"
                      + ("" if was_held else "   (was not held)"))
            self.send_json({"outcome": "released", "path": target})
            return

        self.send_json({"error": f"not served by the stub: {path}"}, 404)

    def handle_write(self, body: dict) -> None:
        target = body.get("path", "")
        value = body.get("value")
        action = body.get("action", "override")
        actor = body.get("actor", "?")

        point = BY_PATH.get(target)
        if point is None:
            self.note(f"WRITE  404  {target}   (no such point)")
            self.send_json(
                {"outcome": "refused", "message": f"no such point: {target}"},
                409)
            return
        if not point.get("allow_write"):
            self.note(f"WRITE  409  {target} = {value!r}   (allow_write off)")
            self.send_json(
                {"outcome": "refused",
                 "message": "writing this point has not been allowed"},
                409)
            return

        stored = coerce(point, value)
        with LOCK:
            STATE[target] = stored
            HELD[target] = {
                "value": stored,
                "level": point.get("write_level"),
                "actor": actor,
                "at": datetime.now().isoformat(timespec="seconds"),
            }
        self.note(f"WRITE  ok   {target} = {stored!r}   "
                  f"({action}, level {point.get('write_level')}, by {actor})")
        self.send_json({
            "outcome": "applied",
            "path": target,
            "value": stored,
            "level": point.get("write_level"),
            "message": "applied",
        })


class Server(ThreadingHTTPServer):
    """A server that does not shout when a client hangs up.

    Home Assistant polls on an interval and aiohttp recycles keep-alive
    connections, so the client closing one mid-idle is routine. The stdlib
    treats it as an unhandled error and prints a forty-line traceback for
    each one, which buries the WRITE lines that are the only reason to be
    watching this terminal -- and reads, to anyone running this for the
    first time, as the stub being broken.

    Anything that is not a dropped connection still gets printed, on one
    line, because a real fault in here must not be silent.
    """

    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        err = sys.exc_info()[1]
        if isinstance(err, ConnectionError):
            return
        print(f"[{stamp()}] handler error: {type(err).__name__}: {err}",
              flush=True)


def lan_address() -> str:
    """The address Home Assistant should be pointed at.

    Found by asking the OS which interface it would use to reach the
    outside, which beats guessing between a VPN adapter and the real one.
    No packet is sent.
    """
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))  # RFC 5737, routed nowhere
        return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


USAGE = """A stand-in for the Niagara add-on, for testing the write path
with no station.

    python3 fake-addon.py [port]      default 8099

Serves the endpoints the Niagara BMS integration calls, with a point list
that exercises every branch of it. Writes are applied here and read back.
Nothing it does touches a building."""


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] in {"-h", "--help", "help"}:
        print(USAGE)
        return 0
    # 8099 is the add-on's own ingress port, which is what the integration
    # offers as its default, so leaving it alone saves a step.
    if args:
        try:
            port = int(args[0])
        except ValueError:
            print(f"not a port number: {args[0]!r}",
                  file=sys.stderr)
            print(file=sys.stderr)
            print(USAGE, file=sys.stderr)
            return 2
        if not 1 <= port <= 65535:
            print(f"port out of range: {port}", file=sys.stderr)
            return 2
    else:
        port = 8099

    try:
        server = Server(("0.0.0.0", port), Handler)
    except OSError as err:
        # Overwhelmingly "already in use", which on a second run is the first
        # copy still holding the port -- worth saying rather than a traceback.
        print(f"cannot listen on port {port}: {err}", file=sys.stderr)
        print("Another copy may already be running. Stop it, or pass a",
              file=sys.stderr)
        print("different port:  python3 fake-addon.py 9000", file=sys.stderr)
        return 1

    writable = [p for p in POINTS if p.get("allow_write")]
    print(f"Fake Niagara add-on on port {port}")
    print(f"Point Home Assistant at:  http://{lan_address()}:{port}")
    print()
    print(f"{len(POINTS)} points, {len(writable)} of them allowed for writing,")
    print("which should produce 28 entities:")
    print("  4 number        SupplyAirSetpoint (slider 10-20), DuctPressure-")
    print("                  Setpoint (box), UnboundedSetpoint (box),")
    print("                  FanSpeedCommand (slider 0-100)")
    print("  2 switch        FanEnable, ReceptacleCircuit (outlet)")
    print("  1 select        OccupancyCommand")
    print("  12 binary_sens  2 boolean, 9 held, 1 anything-held")
    print("  9 sensor        upstream's read-only one per non-boolean point")
    print()
    print("NO control for ModeCommand (enum, empty range), StatusText")
    print("(string), or NotAllowedSetpoint (allow_write off) -- the first two")
    print("still get a held sensor, the third does not.")
    print("Writable points appear TWICE, as a sensor and as a control. That")
    print("is upstream's sensor plus this fork's control, and is expected.")
    print()
    print("Writes are applied here and read back, so the round trip is real.")
    print("Ctrl-C to stop.")
    print()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped.")
        if JOURNAL:
            print(f"\n{len(JOURNAL)} requests worth noting:")
            for line in JOURNAL:
                print(" ", line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
