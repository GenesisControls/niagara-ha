"""The datalink seam: does it really build, and does the IP really stay in it.

Two jobs here, and the second is the one that will matter in six months.

First, that the Network Port object is *actually* wired the way bacpypes3
needs. This is not a theoretical worry -- the first version of this module
built the object from a JSON dict, which `Application.from_json` accepts
without complaint and then binds **no link layer at all**: no error, no
traffic. So the build tests assert `app.link_layers` and the link layer's
concrete type rather than comparing configuration, because configuration that
looks right and binds nothing is exactly the failure mode.

Second, that no IP addressing leaks above `datalink.py`. BACnet/SC plugs in
below the network layer; one stray `f"{host}:{port}"` in a client is enough
to turn a config change into a port. That is asserted by reading the source
of every module above this one, because the leak that matters is the
accidental one and nobody reviews for it.

The build tests bind to 127.0.0.1 on ports above the BACnet range, so they
touch no network and cannot collide with a real station.
"""

from __future__ import annotations

import asyncio
import io
import re
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from datalink import (  # noqa: E402
    DEFAULT_PORT,
    MAX_DEVICE_INSTANCE,
    ApplicationSpec,
    Datalink,
    DatalinkUnavailable,
    DeviceIdentity,
    IPv4Datalink,
    SecureConnectDatalink,
    build_application,
)

IDENTITY = DeviceIdentity(instance=599, name="Home Assistant")


# ── Configuration, which needs no bacpypes3 ─────────────────────────────────

def test_an_address_without_a_prefix_length_is_refused():
    """BACnet/IP needs the broadcast address, and a bare host address does
    not determine it: a /24 and a /16 broadcast to different places. Silently
    assuming one would mean discovery that works on one site and not the
    next, for a reason nobody would look for."""
    with pytest.raises(ValueError, match="prefix length"):
        IPv4Datalink("192.0.2.10")


def test_a_port_in_the_address_is_refused_in_favour_of_the_field():
    """bacpypes3 takes host/prefix:port as one string, so both spellings
    would work and a site could end up with the port in two places
    disagreeing. One place, and it is the field."""
    with pytest.raises(ValueError, match="port field"):
        IPv4Datalink("192.0.2.10/24:47809")


@pytest.mark.parametrize("port", [0, -1, 65536])
def test_an_impossible_port_is_refused(port):
    with pytest.raises(ValueError, match="usable UDP port"):
        IPv4Datalink("192.0.2.10/24", port=port)


def test_the_port_defaults_to_the_standard_one_and_can_be_changed():
    assert IPv4Datalink("192.0.2.10/24").port == DEFAULT_PORT
    assert IPv4Datalink("192.0.2.10/24", port=47809).bacnet_address == \
        "192.0.2.10/24:47809"


def test_foreign_mode_without_a_bbmd_is_refused():
    """A foreign device registers with a BBMD to receive broadcasts from
    another subnet. Foreign mode with nothing to register with is a
    configuration that looks fine and discovers nothing."""
    with pytest.raises(ValueError, match="bbmd_address"):
        IPv4Datalink("192.0.2.10/24", mode="foreign")


def test_a_zero_registration_lifetime_is_refused():
    """The registration is renewed on this interval; zero would never hold."""
    with pytest.raises(ValueError, match="bbmd_lifetime"):
        IPv4Datalink("192.0.2.10/24", mode="foreign",
                     bbmd_address="198.51.100.5", bbmd_lifetime=0)


def test_an_unknown_mode_is_refused():
    with pytest.raises(ValueError, match="'normal', 'foreign' or 'bbmd'"):
        IPv4Datalink("192.0.2.10/24", mode="mstp")


def test_a_bdt_on_a_non_bbmd_is_refused():
    """Setting peer BBMDs on a normal or foreign device is a sign somebody
    meant mode='bbmd'. Accepting and ignoring it would be worse."""
    with pytest.raises(ValueError, match="only applies to mode 'bbmd'"):
        IPv4Datalink("192.0.2.10/24",
                     broadcast_distribution_table=("198.51.100.5",))


def test_a_bbmd_includes_itself_in_its_own_table():
    """The standard has a BBMD's BDT contain an entry for itself. A table
    without it is accepted by everything and quietly fails to relay, so it is
    added here rather than left to whoever writes the config."""
    link = IPv4Datalink("192.0.2.10/24", mode="bbmd",
                        broadcast_distribution_table=("198.51.100.5",))
    assert link._bdt() == ["192.0.2.10:47808", "198.51.100.5:47808"]


def test_a_bbmd_that_already_lists_itself_is_not_listed_twice():
    link = IPv4Datalink("192.0.2.10/24", mode="bbmd",
                        broadcast_distribution_table=("192.0.2.10", "198.51.100.5"))
    assert link._bdt().count("192.0.2.10:47808") == 1


def test_bdt_entries_inherit_the_configured_port_but_may_override_it():
    """Peers are normally on the same port; one that is not has to be able to
    say so."""
    link = IPv4Datalink("192.0.2.10/24", port=47809, mode="bbmd",
                        broadcast_distribution_table=("198.51.100.5",
                                                      "203.0.113.7:47808"))
    assert link._bdt() == ["192.0.2.10:47809", "198.51.100.5:47809",
                           "203.0.113.7:47808"]


@pytest.mark.parametrize("address", ["192.0.2.10/24", "198.51.100.5/16"])
def test_plausible_addresses_are_accepted(address):
    assert IPv4Datalink(address).address == address


def test_describe_says_the_link_is_unauthenticated():
    """It appears in a log at startup. On a protocol with no authentication
    at all, saying so once per boot is the cheapest honest thing available."""
    assert "unauthenticated" in IPv4Datalink("192.0.2.10/24").describe()


def test_describe_names_the_mode_that_is_actually_in_use():
    """A foreign device that silently stopped renewing looks identical to a
    normal one until you read this line."""
    foreign = IPv4Datalink("192.0.2.10/24", mode="foreign",
                           bbmd_address="198.51.100.5").describe()
    assert "foreign device registered with 198.51.100.5" in foreign

    bbmd = IPv4Datalink("192.0.2.10/24", mode="bbmd",
                        broadcast_distribution_table=("198.51.100.5",)).describe()
    assert "BBMD with 1 peer(s)" in bbmd


# ── Device identity ─────────────────────────────────────────────────────────

def test_a_device_needs_a_name():
    """Unique across the internetwork, and what operators see in a list."""
    with pytest.raises(ValueError, match="object-name"):
        DeviceIdentity(instance=599, name="   ")


@pytest.mark.parametrize("instance", [-1, 4194303, 5_000_000])
def test_an_out_of_range_device_instance_is_refused(instance):
    """4194303 means 'unconfigured' and cannot be claimed; a duplicate or
    illegal instance is the classic appears-and-disappears fault."""
    with pytest.raises(ValueError, match="outside 0"):
        DeviceIdentity(instance=instance, name="Home Assistant")


def test_the_highest_legal_instance_is_accepted():
    assert DeviceIdentity(instance=MAX_DEVICE_INSTANCE, name="HA").instance \
        == MAX_DEVICE_INSTANCE


def test_describe_carries_the_location_when_there_is_one():
    assert "at Plant Room" in DeviceIdentity(
        instance=599, name="Home Assistant", location="Plant Room").describe()


# ── The SC refusal, which has to teach rather than just fail ────────────────

def test_describe_never_leaks_the_key_material():
    """A describe() line goes to logs and bug reports."""
    link = SecureConnectDatalink(
        hub_uri="wss://192.0.2.10:443/hub",
        certificate="-----BEGIN CERTIFICATE-----AAAA",
        private_key="-----BEGIN PRIVATE KEY-----SECRETSECRET",
        ca_certificate="-----BEGIN CERTIFICATE-----BBBB",
    )
    described = link.describe()
    assert "SECRET" not in described
    assert "BEGIN PRIVATE KEY" not in described
    assert "BEGIN CERTIFICATE" not in described
    assert "wss://192.0.2.10:443/hub" in described


def test_sc_with_no_certificate_says_so():
    """There is no password in BACnet/SC -- the certificate IS the
    authentication -- so a missing one is not a detail."""
    assert "NO client certificate" in SecureConnectDatalink(
        hub_uri="wss://192.0.2.10:443/hub").describe()


def test_sc_refuses_with_the_reason_and_what_to_watch():
    """Configurable before it is buildable, on purpose: a site can be
    described correctly now. But the failure has to say why, or it reads as a
    bug in this code rather than a gap in the library."""
    link = SecureConnectDatalink(hub_uri="wss://192.0.2.10:443/hub")
    with pytest.raises(DatalinkUnavailable) as caught:
        link.network_port()
    message = str(caught.value)
    assert "sc/link.py" in message
    assert "secureConnect" in message
    assert "BACpypes3/pull/149" in message
    assert "trust boundary" in message, \
        "it must also say what to do in the meantime"


def test_both_datalinks_satisfy_the_protocol():
    """Structural, not nominal: if one grows a method the other lacks, code
    above here would start depending on which datalink it had."""
    for link in (IPv4Datalink("192.0.2.10/24"),
                 SecureConnectDatalink(hub_uri="wss://192.0.2.10/hub")):
        assert isinstance(link, Datalink)


# ── Does it actually build? ─────────────────────────────────────────────────

bacpypes3 = pytest.importorskip("bacpypes3",
                                reason="the build tests need the real library")


def in_a_loop(call, settle: float = 0.0):
    """Run `call` inside an event loop, because bacpypes3 needs one.

    Not only to open a socket: `bacpypes3.local.object.Object.__init__` ends
    with `asyncio.ensure_future(self._post_init())`, so merely *constructing*
    any local object outside a running loop schedules a task on no loop. On
    Python 3.12 the first offence is a DeprecationWarning and later ones are
    `RuntimeError: There is no current event loop`, which makes the symptom
    appear in whichever test happens to run second. So every test that builds
    an object goes through here.
    """
    async def run():
        result = call()
        # Let the _post_init tasks actually start, so the loop is not closed
        # out from under them ("Task was destroyed but it is pending").
        await asyncio.sleep(settle)
        return result
    return asyncio.run(run())


def test_constructing_an_object_outside_a_loop_is_the_trap_it_looks_like():
    """Asserted rather than just documented: this is the constraint that
    shapes the whole module, and if a future bacpypes3 relaxes it the
    docstrings above should stop warning about it.

    In a subprocess on purpose. The first construction outside a loop only
    warns and leaves a loop behind, so in-process the symptom lands in
    whichever test runs next -- which is exactly why it is worth pinning, and
    also why it cannot be pinned in a shared interpreter.
    """
    source = (
        "import sys, warnings; sys.path.insert(0, %r)\n"
        "warnings.simplefilter('error', DeprecationWarning)\n"
        "from datalink import DeviceIdentity\n"
        "DeviceIdentity(instance=599, name='HA').device_object()\n"
    ) % str(SRC)
    finished = subprocess.run([sys.executable, "-I", "-c", source],
                              capture_output=True, text=True)
    assert finished.returncode != 0, \
        "constructing a local object outside an event loop now succeeds; " \
        "if bacpypes3 has relaxed this, drop the warnings in datalink.py"
    assert "event loop" in finished.stderr


def test_sc_is_refused_through_the_spec_too():
    """Not only when network_port is called directly: building an
    application from an SC spec must fail the same way."""
    spec = ApplicationSpec(
        identity=IDENTITY,
        datalink=SecureConnectDatalink(hub_uri="wss://192.0.2.10/hub"),
    )
    with pytest.raises(DatalinkUnavailable):
        in_a_loop(spec.object_list)


def test_client_only_is_valid():
    """Publishing nothing is a legitimate configuration: discover, read and
    write other devices while serving only a device object."""
    spec = ApplicationSpec(IDENTITY, IPv4Datalink("192.0.2.10/24"))
    assert len(in_a_loop(spec.object_list)) == 2


def test_an_unset_identity_field_is_absent_rather_than_blank():
    """A present-but-empty `location` reads to an operator as "somebody
    configured this and left it blank"."""
    plain, located = in_a_loop(lambda: (
        DeviceIdentity(instance=599, name="HA").device_object(),
        DeviceIdentity(instance=599, name="HA",
                       location="Plant Room").device_object(),
    ))
    assert plain.location is None
    assert located.location == "Plant Room"


def build_in_a_loop(make_spec):
    """Takes a factory, not a spec, because any published object in the spec
    has to be constructed inside the loop as well -- see `in_a_loop`.

    The sleep lets the datagram endpoint finish being created, so close() is
    not cancelling a half-built transport.
    """
    async def run():
        app = build_application(make_spec())
        await asyncio.sleep(0.05)
        try:
            return (dict(app.link_layers),
                    app.device_object,
                    dict(app.objectIdentifier))
        finally:
            app.close()
    return asyncio.run(run())


@pytest.mark.filterwarnings("ignore::RuntimeWarning")
def test_build_without_an_event_loop_fails_loudly():
    """Documented, because the error comes from deep inside bacpypes3 and
    names asyncio rather than anything in this project."""
    spec = ApplicationSpec(IDENTITY, IPv4Datalink("127.0.0.1/8", port=47820))
    with pytest.raises(RuntimeError):
        build_application(spec)


@pytest.mark.parametrize("port, link, expected_layer", [
    (47821, lambda p: IPv4Datalink("127.0.0.1/8", port=p),
     "NormalLinkLayer"),
    (47822, lambda p: IPv4Datalink("127.0.0.1/8", port=p, mode="foreign",
                                   bbmd_address="127.0.0.1:47899"),
     "ForeignLinkLayer"),
    (47823, lambda p: IPv4Datalink("127.0.0.1/8", port=p, mode="bbmd",
                                   broadcast_distribution_table=("127.0.0.1:47899",)),
     "BBMDLinkLayer"),
])
def test_each_mode_binds_its_own_link_layer(port, link, expected_layer):
    """The test that cannot be faked, and the one that caught the real bug:
    a JSON-built Network Port object is accepted and binds nothing, so only
    the presence and the *type* of the link layer prove the mode took
    effect."""
    from bacpypes3.basetypes import NetworkType
    from bacpypes3.primitivedata import ObjectIdentifier

    layers, _, objects = build_in_a_loop(
        lambda: ApplicationSpec(IDENTITY, link(port)))

    assert layers, "no link layer was bound"
    assert len(layers) == 1, "exactly one network port"
    assert type(next(iter(layers.values()))).__name__ == expected_layer

    network_port = objects[ObjectIdentifier("network-port,1")]
    assert network_port.networkType == NetworkType.ipv4
    assert network_port.address.addrPort == port


def test_the_device_identity_reaches_the_application():
    """Everything an operator sees in a discovery list."""
    identity = DeviceIdentity(
        instance=599, name="Home Assistant", location="Plant Room",
        description="HA BACnet bridge", model_name="niagara-ha",
        vendor_name="Genesis Controls", serial_number="HA-0001")
    _, device, _ = build_in_a_loop(
        lambda: ApplicationSpec(identity,
                                IPv4Datalink("127.0.0.1/8", port=47824)))

    from bacpypes3.primitivedata import ObjectIdentifier
    assert device.objectIdentifier == ObjectIdentifier("device,599")
    assert device.objectName == "Home Assistant"
    assert device.location == "Plant Room"
    assert device.description == "HA BACnet bridge"
    assert device.modelName == "niagara-ha"
    assert device.vendorName == "Genesis Controls"
    assert device.serialNumber == "HA-0001"


def test_a_published_object_reaches_the_application():
    """Client-only is the default; this is the server half's entry point."""
    from bacpypes3.local.analog import AnalogValueObject

    def spec():
        published = AnalogValueObject(
            objectIdentifier=("analog-value", 1), objectName="Zone Setpoint",
            presentValue=21.5, units="degreesCelsius")
        return ApplicationSpec(
            IDENTITY, IPv4Datalink("127.0.0.1/8", port=47825), [published])

    _, _, objects = build_in_a_loop(spec)

    from bacpypes3.primitivedata import ObjectIdentifier
    assert objects[ObjectIdentifier("analog-value,1")].objectName         == "Zone Setpoint"


# ── The discipline ──────────────────────────────────────────────────────────

#: Things that mean somebody is addressing BACnet by IP above the datalink.
LEAKS = (
    re.compile(r"\b47808\b"),
    re.compile(r"\b0xBAC0\b", re.I),
    re.compile(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"),
    re.compile(r"\bbroadcast_address\b"),
    re.compile(r"\bsocket\b"),
)


def modules_above_the_datalink() -> list[Path]:
    return sorted(p for p in SRC.rglob("*.py") if p.name != "datalink.py")


def test_no_ip_addressing_leaks_above_the_datalink():
    """The one rule that keeps BACnet/SC a config change.

    Addresses in a comment or a docstring are fine -- RFC 5737 examples are
    how the docs explain themselves. What is not fine is one in code.
    """
    offenders: list[str] = []
    for path in modules_above_the_datalink():
        for number, line in enumerate(
                io.open(path, encoding="utf-8").read().split("\n"), 1):
            code = line.split("#", 1)[0]
            if not code.strip() or code.lstrip().startswith(('"', "'")):
                continue
            for pattern in LEAKS:
                if pattern.search(code):
                    offenders.append(f"{path.name}:{number}: {line.strip()}")
    assert not offenders, (
        "IP addressing above the datalink; BACnet/SC plugs in below the "
        "network layer, so this would have to be undone:\n  "
        + "\n  ".join(offenders))


def test_the_rule_would_actually_catch_a_leak(tmp_path):
    """A guard nobody has seen fail is a guard nobody should trust."""
    planted = tmp_path / "client.py"
    planted.write_text('TARGET = "192.0.2.10:47808"\n', encoding="utf-8")
    hits = [p for p in LEAKS if p.search(planted.read_text(encoding="utf-8"))]
    assert hits, "the patterns do not catch a hardcoded BACnet/IP target"
