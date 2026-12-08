"""Tests for the oBIX write path added in this fork.

Upstream's ObixClient has _get, _post, batch reads and Watch handling and no
write method at all, because upstream is read-only by decision. These cover
the protocol shapes this fork adds: a value write is a PUT to the point, and
`auto` and `override` are oBIX operations invoked with a POST, because a
writable point's actions are exposed as ops.

The priority level is deliberately absent from every request. It lives on the
export descriptor in the station, and test_no_request_ever_carries_a_priority
is there to keep it that way.
"""
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import obix_client  # noqa: E402
from obix_client import ObixClient  # noqa: E402

NS = 'xmlns="http://obix.org/ns/schema/1.0"'

#: A NumericWritable as a Niagara station presents it: the value on `out`, the
#: priority inputs as siblings, status inside the display string rather than in
#: the status attribute, and the point's actions advertised as ops.
WRITABLE_POINT = f"""<obj {NS} href="/obix/config/AHU1/Setpoint/"
     is="obix:Point control:NumericWritable">
  <real name="out" val="21.5" display="21.5 °C {{ok}}" unit="obix:units/celsius"/>
  <real name="in8" null="true"/>
  <real name="in14" val="21.5"/>
  <real name="fallback" val="18.0"/>
  <op name="set" href="set/" in="obix:WritePointIn" out="obix:Point"/>
  <op name="auto" href="auto/"/>
  <op name="override" href="override/"/>
</obj>"""

#: The same point on a station that exports it read-only: no ops, plain
#: NumericPoint. This is what the 897 HVAC command points looked like.
READ_ONLY_POINT = f"""<obj {NS} href="/obix/config/AHU1/Temp/"
     is="obix:Point control:NumericPoint">
  <real name="out" val="19.0" display="19.0 °C {{ok}}"/>
</obj>"""

ERR = f'<err {NS} display="user cannot write this object"/>'
ACK = f'<obj {NS}/>'


class FakeResponse:
    def __init__(self, text: str):
        self.text = text

    def raise_for_status(self):
        return None


class FakeSession:
    """Serves canned oBIX documents and records what was sent."""

    def __init__(self, routes: dict[str, str] | None = None, default: str = ACK):
        self.routes = routes or {}
        self.default = default
        self.gets: list[str] = []
        self.puts: list[tuple[str, str]] = []
        self.posts: list[tuple[str, str]] = []

    def _answer(self, url: str) -> FakeResponse:
        for suffix, body in self.routes.items():
            if url.endswith(suffix):
                return FakeResponse(body)
        return FakeResponse(self.default)

    def get(self, url, timeout=None):
        self.gets.append(url)
        return self._answer(url)

    def put(self, url, data=None, timeout=None):
        self.puts.append((url, data))
        return self._answer(url)

    def post(self, url, data=None, timeout=None):
        self.posts.append((url, data))
        return self._answer(url)


@pytest.fixture
def client():
    c = ObixClient("192.0.2.10", "obixUser", "secret", port=443)
    return c


def with_session(client, routes=None, default=ACK):
    session = FakeSession(routes, default)
    client._session = session
    return session


# ── Discovering what a point can do ──────────────────────────────────────────

def test_point_ops_resolves_each_op_against_the_point(client):
    with_session(client, {"/config/AHU1/Setpoint/": WRITABLE_POINT})
    ops = client.point_ops("/config/AHU1/Setpoint/")
    assert ops == {
        "set": "/config/AHU1/Setpoint/set/",
        "auto": "/config/AHU1/Setpoint/auto/",
        "override": "/config/AHU1/Setpoint/override/",
    }


def test_a_point_with_no_ops_advertises_none(client):
    with_session(client, {"/config/AHU1/Temp/": READ_ONLY_POINT})
    assert client.point_ops("/config/AHU1/Temp/") == {}


def test_point_ops_of_an_unreachable_point_is_empty_not_an_exception(client):
    with_session(client, default=ERR)
    assert client.point_ops("/config/AHU1/Setpoint/") == {}


# ── Writing a value ──────────────────────────────────────────────────────────

def test_write_point_puts_a_typed_value_element(client):
    session = with_session(client)
    assert client.write_point("/config/AHU1/Setpoint/", "real", "21.5") is True
    url, body = session.puts[0]
    assert url == "https://192.0.2.10:443/obix/config/AHU1/Setpoint/"
    assert body == '<real val="21.5"/>'


def test_the_element_name_is_the_type_it_was_given(client):
    """It must match the point or Niagara rejects the write, which is why it
    comes from writer.encode() and not from the Python value."""
    session = with_session(client)
    client.write_point("/p/", "bool", "true")
    client.write_point("/p/", "enum", "Cool")
    client.write_point("/p/", "int", "3")
    assert [body for _, body in session.puts] == [
        '<bool val="true"/>', '<enum val="Cool"/>', '<int val="3"/>',
    ]


def test_a_value_is_escaped_into_the_attribute(client):
    session = with_session(client)
    client.write_point("/p/", "enum", 'A & B "C"')
    assert session.puts[0][1] == '<enum val="A &amp; B &quot;C&quot;"/>'


def test_a_refused_write_returns_false_rather_than_raising(client):
    """A permission error on one point must not take down a poll cycle."""
    with_session(client, default=ERR)
    assert client.write_point("/config/AHU1/Setpoint/", "real", "21.5") is False


def test_a_write_uses_put_and_never_post(client):
    """GET reads, PUT writes, POST invokes. Writing with POST would invoke
    whatever operation the path happens to name."""
    session = with_session(client)
    client.write_point("/config/AHU1/Setpoint/", "real", "21.5")
    assert session.puts and not session.posts


# ── Releasing ────────────────────────────────────────────────────────────────

def test_release_invokes_the_points_auto_action(client):
    session = with_session(client, {"/config/AHU1/Setpoint/": WRITABLE_POINT})
    assert client.release_point("/config/AHU1/Setpoint/") is True
    url, body = session.posts[0]
    assert url == "https://192.0.2.10:443/obix/config/AHU1/Setpoint/auto/"
    assert body == "<obj/>"


def test_release_on_a_station_that_does_not_advertise_auto_fails_loudly(client):
    """If `auto` is not there this station cannot release what it holds, and
    that has to be visible before anything is held - not after."""
    with_session(client, {"/config/AHU1/Temp/": READ_ONLY_POINT})
    assert client.release_point("/config/AHU1/Temp/") is False


def test_invoke_op_reports_what_the_point_does_advertise(client, caplog):
    with_session(client, {"/config/AHU1/Setpoint/": WRITABLE_POINT})
    assert client.invoke_op("/config/AHU1/Setpoint/", "emergencyAuto") is False
    assert "auto, override, set" in caplog.text


# ── Override with a duration ─────────────────────────────────────────────────

def test_override_sends_a_value_and_a_duration(client):
    """The preferred write: Niagara expires the hold itself, so it survives
    Home Assistant being restarted without a dead-man timer here."""
    session = with_session(client, {"/config/AHU1/Setpoint/": WRITABLE_POINT})
    assert client.override_point(
        "/config/AHU1/Setpoint/", "real", "22.0", "PT30M") is True
    url, body = session.posts[0]
    assert url.endswith("/config/AHU1/Setpoint/override/")
    assert '<real name="value" val="22.0"/>' in body
    assert '<reltime name="duration" val="PT30M"/>' in body
    assert body.startswith("<obj>") and body.endswith("</obj>")


def test_override_is_refused_when_the_point_has_no_override_op(client):
    with_session(client, {"/config/AHU1/Temp/": READ_ONLY_POINT})
    assert client.override_point("/config/AHU1/Temp/", "real", "22.0", "PT30M") \
        is False


# ── The priority array ───────────────────────────────────────────────────────

def test_the_active_level_is_the_lowest_numbered_non_null_input(client):
    """Derived by the same priority scan Niagara does, rather than read from
    a status attribute - which is empty on these stations, the same reason
    upstream parses status out of the display string."""
    with_session(client, {"/config/AHU1/Setpoint/": WRITABLE_POINT})
    priority = client.read_priority_array("/config/AHU1/Setpoint/")
    assert priority["inputs"][8] is None
    assert priority["inputs"][14] == "21.5"
    assert priority["active_level"] == 14
    assert priority["fallback"] == "18.0"


def test_a_station_driving_from_above_wins_the_scan(client):
    """The whole safety argument in one assertion: with the station holding
    level 8, Home Assistant's level 14 is not the active one."""
    held = WRITABLE_POINT.replace('<real name="in8" null="true"/>',
                                  '<real name="in8" val="19.0"/>')
    with_session(client, {"/config/AHU1/Setpoint/": held})
    priority = client.read_priority_array("/config/AHU1/Setpoint/")
    assert priority["active_level"] == 8


def test_all_null_inputs_leave_no_active_level(client):
    free = WRITABLE_POINT.replace('<real name="in14" val="21.5"/>',
                                  '<real name="in14" null="true"/>')
    with_session(client, {"/config/AHU1/Setpoint/": free})
    assert client.read_priority_array("/config/AHU1/Setpoint/")["active_level"] \
        is None


def test_an_unreachable_point_gives_an_empty_priority_array(client):
    with_session(client, default=ERR)
    priority = client.read_priority_array("/config/AHU1/Setpoint/")
    assert priority == {"inputs": {}, "active_level": None, "fallback": None}


# ── The writability probe ────────────────────────────────────────────────────

def test_the_probe_reports_writable_and_what_release_is_available(client):
    with_session(client, {"/config/AHU1/Setpoint/": WRITABLE_POINT})
    probe = client.probe_writability("/config/AHU1/Setpoint/")
    assert probe["exists"] is True
    assert probe["writable"] is True
    assert probe["point_type"] == "numeric"
    assert probe["can_release"] is True
    assert probe["can_override"] is True
    assert probe["priority"]["active_level"] == 14
    assert probe["value"] == "21.5"


def test_the_probe_distinguishes_a_read_only_point(client):
    """This is the report whose absence let upstream conclude a 2,801-point
    station had nothing worth writing: zero of 897 HVAC command points were
    writable, because nothing had been exported for writing."""
    with_session(client, {"/config/AHU1/Temp/": READ_ONLY_POINT})
    probe = client.probe_writability("/config/AHU1/Temp/")
    assert probe["exists"] is True
    assert probe["writable"] is False
    assert probe["can_release"] is False
    assert probe["ops"] == []


def test_the_probe_of_a_missing_point_says_it_does_not_exist(client):
    with_session(client, default=ERR)
    probe = client.probe_writability("/config/Nope/")
    assert probe["exists"] is False
    assert probe["writable"] is False


# ── The property the design rests on ─────────────────────────────────────────

def test_no_request_ever_carries_a_priority(client):
    """Home Assistant supplies a value and cannot ask for a level, so it
    cannot ask for level 1. The level is fixed on the export descriptor in
    the station, by whoever engineered it.

    If this test ever fails because a level argument was added to the client,
    read docs/DECISION-TRANSPORT.md before changing the test
    (docs/DECISION.md is the superseded oBIX version).
    """
    session = with_session(client, {"/config/AHU1/Setpoint/": WRITABLE_POINT})
    client.write_point("/config/AHU1/Setpoint/", "real", "21.5")
    client.override_point("/config/AHU1/Setpoint/", "real", "22.0", "PT30M")
    client.release_point("/config/AHU1/Setpoint/")

    sent = [body for _, body in session.puts] + [body for _, body in session.posts]
    for body in sent:
        assert "priority" not in body.lower()
        assert "in1" not in body
        assert "level" not in body.lower()


def test_write_methods_take_no_level_argument():
    """Enforced on the signatures themselves, so the property survives a
    refactor that keeps the tests above passing."""
    import inspect
    for name in ("write_point", "override_point", "release_point"):
        params = set(inspect.signature(getattr(ObixClient, name)).parameters)
        assert not params & {"level", "priority", "priority_level"}, name
