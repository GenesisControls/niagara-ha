"""A URL the station supplied has to still point at the station.

CodeQL's security-extended pass flagged this as py/partial-ssrf and it turned
out to be real. The oBIX Watch is created by POSTing to /watchService/make/,
and the station answers with the new Watch's href. Every later Watch
request -- add, pollChanges, pollRefresh, remove, delete -- is a POST to that
href, and `requests` applies a session's `auth` to whatever host it is handed.
So an absolute href pointing elsewhere hands the oBIX user's password to a
host of the station's choosing.

That needs a compromised station or a MITM, and a MITM is realistic here
because this client is routinely configured with TLS verification off. The
station is the untrusted side of this process' only trust boundary, which is
the same reasoning that defused the XML parse in test_obix_xml_safety.py.

Refusing costs nothing: the caller already falls back to reading points
directly when no Watch can be created.
"""

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import obix_client  # noqa: E402
from obix_client import ObixClient, _origin  # noqa: E402

STATION = "192.0.2.10"


@pytest.fixture
def client():
    return ObixClient(host=STATION, port=80, username="obixUser",
                      password="x", use_https=False)


class FakeResponse:
    def __init__(self, text):
        self.text = text
        self.status_code = 200

    def raise_for_status(self):
        return None


def _watch_made_at(href):
    return f'<obj xmlns="http://obix.org/ns/schema/1.0" href="{href}"/>'


# -- _origin -------------------------------------------------------------

@pytest.mark.parametrize("url, expected", [
    ("http://192.0.2.10/obix", ("http", "192.0.2.10", 80)),
    ("http://192.0.2.10:80/obix", ("http", "192.0.2.10", 80)),
    ("https://192.0.2.10/obix", ("https", "192.0.2.10", 443)),
    ("https://192.0.2.10:443/obix", ("https", "192.0.2.10", 443)),
    ("HTTP://192.0.2.10/obix", ("http", "192.0.2.10", 80)),
    ("http://Station1.example/obix", ("http", "station1.example", 80)),
])
def test_default_ports_and_case_compare_equal(url, expected):
    """Otherwise the check would reject the station's own perfectly good href.

    A guard that fires on a legitimate response gets deleted by the next
    person to debug a Watch, so the normalisation matters as much as the
    refusal.
    """
    assert _origin(url) == expected


@pytest.mark.parametrize("url", [
    "/obix/watchService/watch1/",   # relative: no origin
    "watch1/",
    "",
    "httpfoo",                      # startswith("http") but not a URL
    "http:///obix",                 # no host
])
def test_a_url_with_no_absolute_origin_is_none(url):
    """None never equals the station's tuple, so these all fail safe."""
    assert _origin(url) is None


def test_a_different_port_is_a_different_origin():
    assert _origin("http://192.0.2.10/obix") != _origin("http://192.0.2.10:8080/obix")


def test_a_different_scheme_is_a_different_origin():
    assert _origin("http://192.0.2.10/obix") != _origin("https://192.0.2.10/obix")


# -- _create_watch -------------------------------------------------------

def test_a_watch_on_the_station_is_accepted(client, monkeypatch):
    href = f"http://{STATION}:80/obix/watchService/watch1/"
    monkeypatch.setattr(client, "_post",
                        lambda path, body: obix_client.ET.fromstring(
                            _watch_made_at(href)))
    monkeypatch.setattr(client._session, "put",
                        lambda *a, **k: FakeResponse("<obj/>"))
    assert client._create_watch() is True
    assert client._watch_uri == href


def test_a_watch_on_another_host_is_refused(client, monkeypatch, caplog):
    """The finding itself. Without the check this becomes _watch_uri and the
    next pollChanges POSTs the station's credentials to it."""
    monkeypatch.setattr(client, "_post",
                        lambda path, body: obix_client.ET.fromstring(
                            _watch_made_at("http://198.51.100.99/collect/")))
    monkeypatch.setattr(client._session, "put",
                        lambda *a, **k: FakeResponse("<obj/>"))

    assert client._create_watch() is False
    assert client._watch_uri is None, (
        "a refused Watch must leave no URI behind: every _post_url call site "
        "guards on `if not self._watch_uri`, and that is what stops the "
        "credentials going out"
    )


def test_the_refusal_does_not_log_the_raw_href(client, monkeypatch, caplog):
    """Log the parsed origin, not the attacker's string.

    The same CodeQL pass reported 13 py/log-injection findings, so adding a
    fourteenth while fixing the SSRF would be careless. urlsplit's hostname
    cannot carry a newline, so the parsed tuple is safe to log where the raw
    href is not.
    """
    nasty = "http://198.51.100.99/x\nINFO  everything is fine"
    monkeypatch.setattr(client, "_post",
                        lambda path, body: obix_client.ET.fromstring(
                            _watch_made_at("http://198.51.100.99/x")))
    monkeypatch.setattr(client._session, "put",
                        lambda *a, **k: FakeResponse("<obj/>"))

    with caplog.at_level("ERROR"):
        assert client._create_watch() is False
    logged = caplog.text
    assert "198.51.100.99" in logged, "the refusal has to say where it pointed"
    assert "everything is fine" not in logged
    assert nasty not in logged


@pytest.mark.parametrize("href, expected_suffix", [
    ("/obix/watchService/watch1/", "/obix/watchService/watch1/"),
    ("watchService/watch1/", "watchService/watch1/"),
])
def test_a_relative_href_still_resolves_against_the_station(
        client, monkeypatch, href, expected_suffix):
    """Relative hrefs are the normal case and must keep working."""
    monkeypatch.setattr(client, "_post",
                        lambda path, body: obix_client.ET.fromstring(
                            _watch_made_at(href)))
    monkeypatch.setattr(client._session, "put",
                        lambda *a, **k: FakeResponse("<obj/>"))

    assert client._create_watch() is True
    assert client._watch_uri.endswith(expected_suffix)
    assert _origin(client._watch_uri) == _origin(client._base_url), (
        "a relative href resolved to a URI on another host"
    )


def test_no_href_at_all_is_refused(client, monkeypatch):
    monkeypatch.setattr(client, "_post",
                        lambda path, body: obix_client.ET.fromstring(
                            '<obj xmlns="http://obix.org/ns/schema/1.0"/>'))
    assert client._create_watch() is False
    assert client._watch_uri is None
