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
below the network layer; one stray host-and-port composition in a client is
enough to turn a config change into a port.

That second job was itself broken, and the way it was broken is worth
recording. The guard globbed `bacnet/src/*.py`, excluded `datalink.py`, and
`bacnet/src/` contains nothing else -- so it scanned an empty list and
asserted `not []`. The suite's headline test had never looked at a line of
code, and would have stayed green for as long as the project put its modules
anywhere else. It is now in `leakguard.py`, tested against planted leaks, and
the repository scan refuses to report success when it finds nothing to scan.

The build tests bind to 127.0.0.1 on ports above the BACnet range, so they
touch no network and cannot collide with a real station.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SRC = HERE.parents[0] / "src"
REPO = HERE.parents[1]
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(HERE))

import leakguard  # noqa: E402

from datalink import (  # noqa: E402
    DEFAULT_PORT,
    MAX_BBMD_LIFETIME,
    MAX_DEVICE_INSTANCE,
    MAX_NETWORK_NUMBER,
    ApplicationSpec,
    Datalink,
    DatalinkUnavailable,
    DeviceIdentity,
    IPv4Datalink,
    SecureConnectDatalink,
    build_application,
    close_application,
)

IDENTITY = DeviceIdentity(instance=599, name="Home Assistant")


# -- Address configuration, which needs no bacpypes3 -------------------------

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


@pytest.mark.parametrize("prefix", [31, 32])
def test_a_prefix_with_no_broadcast_address_is_refused(prefix):
    """The one the prefix-length rule was supposed to catch and did not.

    A /31 or /32 builds perfectly: bacpypes3 skips the broadcast listener when
    the broadcast tuple equals the host tuple, leaves `broadcast_address`
    None, and then raises RuntimeError("no broadcast") from inside an asyncio
    task on the first Who-Is. Binding successfully and never discovering
    anything is precisely the failure this field exists to prevent.
    """
    with pytest.raises(ValueError, match="no broadcast address"):
        IPv4Datalink(f"192.0.2.10/{prefix}")


@pytest.mark.parametrize("address", [
    "999.1.1.1/24",            # octet out of range
    "192.0.2.10/99",           # impossible netmask
    "station.example.com/24",  # a name, not an address
    "192.0.2.10/24/8",         # two prefixes
    "/24",                     # no host
])
def test_a_malformed_address_is_a_config_error_not_a_library_crash(address):
    """All of these used to get through `__post_init__` and fail deep inside
    bacpypes3 at build time, with a NetmaskValueError or an AddressValueError
    naming neither the setting nor the file. The checks use the standard
    library only, so configuration stays validatable without bacpypes3 and
    without an event loop."""
    with pytest.raises(ValueError):
        IPv4Datalink(address)


@pytest.mark.parametrize("port", [0, -1, 65536])
def test_an_impossible_port_is_refused(port):
    with pytest.raises(ValueError, match="usable UDP port"):
        IPv4Datalink("192.0.2.10/24", port=port)


def test_the_port_defaults_to_the_standard_one_and_can_be_changed():
    assert IPv4Datalink("192.0.2.10/24").port == DEFAULT_PORT
    assert IPv4Datalink("192.0.2.10/24", port=47809).bacnet_address == \
        "192.0.2.10/24:47809"


@pytest.mark.parametrize("address", ["192.0.2.10/24", "198.51.100.5/16"])
def test_plausible_addresses_are_accepted(address):
    """Asserts the composed bacpypes3 address, not merely that the dataclass
    stored the string it was handed -- which would pass with the whole
    address pipeline broken."""
    assert IPv4Datalink(address).bacnet_address == f"{address}:{DEFAULT_PORT}"


# -- Network number ----------------------------------------------------------

@pytest.mark.parametrize("number", [-1, 65535, 70000])
def test_an_out_of_range_network_number_is_refused(number):
    """65535 is reserved by ASHRAE 135 and used to be accepted silently; -1
    and 70000 failed inside bacpypes3 at build time, one of them with an
    empty message."""
    with pytest.raises(ValueError, match="network_number"):
        IPv4Datalink("192.0.2.10/24", network_number=number)


def test_the_highest_legal_network_number_is_accepted():
    link = IPv4Datalink("192.0.2.10/24", network_number=MAX_NETWORK_NUMBER)
    assert f"network {MAX_NETWORK_NUMBER}" in link.describe()


# -- Foreign device ----------------------------------------------------------

def test_foreign_mode_without_a_bbmd_is_refused():
    """A foreign device registers with a BBMD to receive broadcasts from
    another subnet. Foreign mode with nothing to register with is a
    configuration that looks fine and discovers nothing."""
    with pytest.raises(ValueError, match="bbmd_address"):
        IPv4Datalink("192.0.2.10/24", mode="foreign")


def test_a_bbmd_address_outside_foreign_mode_is_refused():
    """Symmetric with the BDT check. Someone who forgot mode='foreign' would
    otherwise get a normal device that never registers, with no error and
    nothing in describe() to show it -- the identical mistake the BDT check
    already exists to catch."""
    with pytest.raises(ValueError, match="only applies to mode 'foreign'"):
        IPv4Datalink("192.0.2.10/24", bbmd_address="198.51.100.5")


@pytest.mark.parametrize("lifetime", [0, -5, MAX_BBMD_LIFETIME + 1])
def test_an_impossible_registration_lifetime_is_refused(lifetime):
    """The registration is renewed on this interval, so 0 would never hold,
    and the property is an Unsigned16 so the upper bound is real."""
    with pytest.raises(ValueError, match="bbmd_lifetime"):
        IPv4Datalink("192.0.2.10/24", mode="foreign",
                     bbmd_address="198.51.100.5", bbmd_lifetime=lifetime)


@pytest.mark.parametrize("bbmd", ["bbmd.example.com", "not-an-address",
                                  "198.51.100.5:notaport", "   "])
def test_a_bbmd_that_is_not_a_literal_address_is_refused(bbmd):
    """bacpypes3's HostNPort raises NotImplementedError("HostNPort by name")
    -- and raises it from inside Application.add_object, where this module
    cannot catch it and the traceback names neither the setting nor the
    value. A hostname is a completely natural thing for an operator to write,
    so it gets a sentence here instead."""
    with pytest.raises(ValueError):
        IPv4Datalink("192.0.2.10/24", mode="foreign", bbmd_address=bbmd)


def test_a_bbmd_address_may_carry_its_own_port():
    link = IPv4Datalink("192.0.2.10/24", mode="foreign",
                        bbmd_address="198.51.100.5:47809")
    assert "198.51.100.5:47809" in link.describe()


# -- BBMD --------------------------------------------------------------------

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
    """Not merely conventional. `ipv4/service.py` re-broadcasts a forwarded
    message on the local subnet only `if self.bbmdAddress in self.bbmdBDT`,
    so without the self entry a two-hop broadcast arriving unicast from a
    peer is never relayed locally. A table without it is accepted by
    everything and then quietly fails to do its job."""
    link = IPv4Datalink("192.0.2.10/24", mode="bbmd",
                        broadcast_distribution_table=("198.51.100.5",))
    assert link._bdt() == ["192.0.2.10:47808", "198.51.100.5:47808"]


@pytest.mark.parametrize("own", ["192.0.2.10", "192.0.2.10:47808"])
def test_a_bbmd_that_already_lists_itself_is_not_listed_twice(own):
    link = IPv4Datalink("192.0.2.10/24", mode="bbmd",
                        broadcast_distribution_table=(own, "198.51.100.5"))
    assert link._bdt().count("192.0.2.10:47808") == 1
    assert len(link._bdt()) == 2


def test_duplicate_bdt_peers_are_collapsed():
    """Compared as parsed (host, port) pairs, not as strings. The link layer
    tolerates a duplicate, but `bbmdBroadcastDistributionTable` is what
    remote peers read back, and a duplicate there carries two different
    broadcast masks."""
    link = IPv4Datalink("192.0.2.10/24", mode="bbmd",
                        broadcast_distribution_table=(
                            "198.51.100.5", "198.51.100.5:47808"))
    assert link._bdt() == ["192.0.2.10:47808", "198.51.100.5:47808"]


def test_bdt_entries_inherit_the_configured_port_but_may_override_it():
    """Peers are normally on the same port; one that is not has to be able to
    say so."""
    link = IPv4Datalink("192.0.2.10/24", port=47809, mode="bbmd",
                        broadcast_distribution_table=("198.51.100.5",
                                                      "203.0.113.7:47808"))
    assert link._bdt() == ["192.0.2.10:47809", "198.51.100.5:47809",
                           "203.0.113.7:47808"]


def test_a_bbmd_with_no_peers_says_it_relays_to_nobody():
    """A legitimate configuration -- a BBMD that exists only to serve foreign
    devices -- but one worth a hint, because it looks like a half-finished
    one."""
    assert "relays to nobody" in IPv4Datalink(
        "192.0.2.10/24", mode="bbmd").describe()


# -- describe() --------------------------------------------------------------

def test_describe_says_the_link_is_unauthenticated():
    """It appears in a log at startup. On a protocol with no authentication
    at all, saying so once per boot is the cheapest honest thing available."""
    assert "unauthenticated" in IPv4Datalink("192.0.2.10/24").describe()


def test_describe_names_the_mode_and_does_not_claim_more_than_config():
    """It reports configuration, which is all it can see. An earlier version
    of this test claimed the line would reveal a foreign device that had
    stopped renewing; it cannot, and saying so was worse than saying
    nothing."""
    foreign = IPv4Datalink("192.0.2.10/24", mode="foreign",
                           bbmd_address="198.51.100.5").describe()
    assert "foreign device registered with 198.51.100.5" in foreign
    assert "renewed every 30s" in foreign

    bbmd = IPv4Datalink("192.0.2.10/24", mode="bbmd",
                        broadcast_distribution_table=("198.51.100.5",)).describe()
    assert "BBMD with 1 peer(s)" in bbmd


# -- Device identity ---------------------------------------------------------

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


def test_describe_flags_the_placeholder_vendor_identifier():
    """0 is ASHRAE itself. Shipping as ASHRAE is the kind of thing nobody
    notices until another tool groups the device oddly."""
    assert "vendor identifier 0" in DeviceIdentity(
        instance=599, name="HA").describe()
    assert "vendor identifier 0" not in DeviceIdentity(
        instance=599, name="HA", vendor_identifier=999).describe()


# -- BACnet/SC configuration -------------------------------------------------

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


def test_an_unencrypted_sc_hub_uri_is_refused():
    """BACnet/SC without TLS is not a degraded mode. The certificate is the
    only authentication there is, so ws:// is no security at all."""
    with pytest.raises(ValueError, match="no security"):
        SecureConnectDatalink(hub_uri="ws://192.0.2.10/hub")


@pytest.mark.parametrize("uri", ["", "   ", "https://192.0.2.10/hub"])
def test_a_missing_or_wrong_scheme_hub_uri_is_refused(uri):
    with pytest.raises(ValueError):
        SecureConnectDatalink(hub_uri=uri)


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


def test_both_datalinks_expose_the_same_surface():
    """`isinstance` against a runtime_checkable Protocol only checks that the
    named members exist -- it ignores signatures and extra attributes, so it
    cannot detect the drift its predecessor claimed to. Compare the public
    surfaces directly instead: if one datalink grows a public method the
    other lacks, code above here can start depending on which one it has.
    """
    for link in (IPv4Datalink("192.0.2.10/24"),
                 SecureConnectDatalink(hub_uri="wss://192.0.2.10/hub")):
        assert isinstance(link, Datalink)

    def methods(cls):
        return {name for name in vars(cls)
                if not name.startswith("_")
                and callable(vars(cls)[name])}

    difference = methods(IPv4Datalink) ^ methods(SecureConnectDatalink)
    assert not difference, (
        "these public methods exist on one datalink and not the other, so "
        "code above the seam could come to depend on which datalink it has: "
        f"{sorted(difference)}")


# -- Does it actually build? -------------------------------------------------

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


def test_build_without_an_event_loop_fails_for_that_reason():
    """In a subprocess, and matching the message.

    Both matter. `pytest.raises(RuntimeError)` alone passed even with the
    device object removed from the spec entirely, because `from_object_list`
    raises bare RuntimeError for "missing device object" too -- so the test
    could not tell the documented failure from an unrelated one. And run
    in-process it left a never-closed event loop as the current one, with two
    abandoned `_post_init` tasks on it, which is the pollution this module's
    own docstring warns about.
    """
    source = (
        "import sys; sys.path.insert(0, %r)\n"
        "from datalink import (ApplicationSpec, DeviceIdentity, "
        "IPv4Datalink, build_application)\n"
        "spec = ApplicationSpec(DeviceIdentity(instance=599, name='HA'),\n"
        "                       IPv4Datalink('127.0.0.1/8', port=47820))\n"
        "try:\n"
        "    build_application(spec)\n"
        "except RuntimeError as err:\n"
        "    print('RAISED:', err)\n"
    ) % str(SRC)
    finished = subprocess.run([sys.executable, "-I", "-c", source],
                              capture_output=True, text=True)
    combined = finished.stdout + finished.stderr
    assert "no running event loop" in combined, \
        f"expected the asyncio reason, got:\n{combined}"


def build_in_a_loop(make_spec):
    """Takes a factory, not a spec, because any published object in the spec
    has to be constructed inside the loop as well -- see `in_a_loop`.

    The sleep lets the datagram endpoint finish being created, so the close
    is not cancelling a half-built transport. Tears down with
    `close_application`, which is what production should use.
    """
    async def run():
        app = build_application(make_spec())
        await asyncio.sleep(0.05)
        try:
            return (dict(app.link_layers),
                    app.device_object,
                    dict(app.objectIdentifier))
        finally:
            close_application(app)
    return asyncio.run(run())


@pytest.mark.parametrize("port, link, expected_layer", [
    (47821, lambda p: IPv4Datalink("127.0.0.1/8", port=p),
     "NormalLinkLayer"),
    (47822, lambda p: IPv4Datalink("127.0.0.1/8", port=p, mode="foreign",
                                   bbmd_address="127.0.0.1:47899"),
     "ForeignLinkLayer"),
    (47823, lambda p: IPv4Datalink(
        "127.0.0.1/8", port=p, mode="bbmd",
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


def test_closing_a_foreign_device_stops_its_registration_renewal():
    """`Application.close` only closes sockets. It never calls
    `BIPForeign.unregister`, so the re-registration callback stays scheduled
    and keeps firing -- in Home Assistant, one leaked timer per config
    reload. `close_application` is the teardown half of this seam.
    """
    async def run():
        spec = ApplicationSpec(
            IDENTITY,
            IPv4Datalink("127.0.0.1/8", port=47826, mode="foreign",
                         bbmd_address="127.0.0.1:47899"))
        app = build_application(spec)
        await asyncio.sleep(0.05)
        link_layer = next(iter(app.link_layers.values()))
        before = link_layer._registration_handle
        close_application(app)
        return before, link_layer._registration_handle

    before, after = asyncio.run(run())
    assert before is not None, "nothing was scheduled, so nothing is proven"
    assert after is None, \
        "the registration renewal is still scheduled after close_application"


def test_the_device_identity_reaches_the_application():
    """Everything an operator sees in a discovery list."""
    from bacpypes3.primitivedata import ObjectIdentifier

    identity = DeviceIdentity(
        instance=599, name="Home Assistant", location="Plant Room",
        description="HA BACnet bridge", model_name="niagara-ha",
        vendor_name="Genesis Controls", serial_number="HA-0001")
    _, device, _ = build_in_a_loop(
        lambda: ApplicationSpec(identity,
                                IPv4Datalink("127.0.0.1/8", port=47824)))

    assert device.objectIdentifier == ObjectIdentifier("device,599")
    assert device.objectName == "Home Assistant"
    assert device.location == "Plant Room"
    assert device.description == "HA BACnet bridge"
    assert device.modelName == "niagara-ha"
    assert device.vendorName == "Genesis Controls"
    assert device.serialNumber == "HA-0001"


def test_which_identity_fields_are_really_absent_when_unset():
    """Pins the honest version of the claim.

    "Unset means absent" is true for location, description and serial number
    and false for the rest: bacpypes3's DeviceObject carries class defaults,
    so omitting vendorName gets "BACpypes" rather than nothing. The earlier
    test checked only `location` -- the one property whose library default
    genuinely is None -- so it passed while the general claim it was named
    after was false.
    """
    plain = in_a_loop(
        lambda: DeviceIdentity(instance=599, name="HA").device_object())

    assert plain.location is None
    assert plain.description is None
    assert plain.serialNumber is None

    # Not absent. Documented in DeviceIdentity for exactly this reason.
    assert plain.vendorName == "BACpypes"
    assert plain.firmwareRevision == "N/A"
    assert plain.applicationSoftwareVersion == "1.0"


def test_a_published_object_reaches_the_application():
    """Client-only is the default; this is the server half's entry point."""
    from bacpypes3.local.analog import AnalogValueObject
    from bacpypes3.primitivedata import ObjectIdentifier

    def spec():
        published = AnalogValueObject(
            objectIdentifier=("analog-value", 1), objectName="Zone Setpoint",
            presentValue=21.5, units="degreesCelsius")
        return ApplicationSpec(
            IDENTITY, IPv4Datalink("127.0.0.1/8", port=47825), [published])

    _, _, objects = build_in_a_loop(spec)
    assert objects[ObjectIdentifier("analog-value,1")].objectName \
        == "Zone Setpoint"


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


# -- The discipline ----------------------------------------------------------

def modules_above_the_datalink() -> list[Path]:
    """Shipped modules that must not know about IP addressing. `datalink.py`
    is the exception, and the tests are not shipped."""
    return sorted(
        path for path in (REPO / "bacnet").rglob("*.py")
        if path.name != "datalink.py"
        and "tests" not in path.parts
        and "__pycache__" not in path.parts
    )


def test_no_ip_addressing_leaks_above_the_datalink():
    """The one rule that keeps BACnet/SC a config change.

    Skips, loudly, while there is nothing above the datalink to scan. That is
    the whole point: the previous version globbed a directory containing only
    `datalink.py`, excluded it, scanned an empty list and asserted `not []`.
    It had never looked at a line of code and would have stayed green however
    much code was added elsewhere.
    """
    paths = modules_above_the_datalink()
    if not paths:
        pytest.skip(
            "no modules above the datalink yet, so there is nothing to scan. "
            "This test must never report success for that reason -- see "
            "test_the_leak_guard_catches_a_real_leak for the guard itself.")

    offenders = leakguard.scan_paths(paths)
    assert not offenders, (
        "IP addressing above the datalink; BACnet/SC plugs in below the "
        "network layer, so this would have to be undone:\n  "
        + "\n  ".join(offenders))


@pytest.mark.parametrize("source, why", [
    ('TARGET = "192.0.2.10:47808"\n', "a hardcoded address and port"),
    ('def url(host, port):\n    return f"{host}:{port}"\n',
     "host and port composed -- the example datalink.py itself uses"),
    ('STATIONS = [\n    "192.0.2.10",\n]\n',
     "an address on a continuation line of a list"),
    ('CONFIG = {\n    "bbmd": "198.51.100.5",\n}\n',
     "an address on a continuation line of a dict"),
    ('STATION_PORT = 47809\n', "a non-standard BACnet port"),
    ('import socket\n', "raw socket use"),
    ('import ipaddress\nN = ipaddress.ip_network("0.0.0.0/0")\n',
     "an address computation"),
])
def test_the_leak_guard_catches_a_real_leak(source, why):
    """A guard nobody has seen fail is a guard nobody should trust -- and
    this one had not been seen, because its self-test ran the regexes over a
    whole file instead of running the scanner.

    Every case here except the first defeated the previous implementation.
    The list and dict ones are the most likely accident of all, and they got
    through because a continuation line inside a literal starts with a quote
    and the old guard skipped any such line as "a docstring".
    """
    assert leakguard.scan_source(source), f"not caught: {why}"


@pytest.mark.parametrize("source", [
    '"""Example: 192.0.2.10/24 is an RFC 5737 address.\n\n'
    'So is 198.51.100.5, on port 47808.\n"""\n',
    'def f():\n    """Explains itself.\n\n'
    '    Bind to 192.0.2.10/24 on port 47808.\n    """\n    return 1\n',
    '# The station at 192.0.2.10:47808 is the example in the docs.\nX = 1\n',
])
def test_the_leak_guard_leaves_documentation_alone(source):
    """RFC 5737 addresses in a comment or a docstring are how the docs
    explain themselves. The previous guard flagged the *body* lines of a
    docstring, because only the first line starts with a quote -- so it would
    have failed on the first module above the datalink that documented itself
    properly."""
    assert not leakguard.scan_source(source), \
        "documentation was flagged as a leak"


def test_the_leak_guard_refuses_source_it_cannot_parse():
    """Silently skipping a file it cannot read would be the same class of
    hole as scanning none at all."""
    with pytest.raises(SyntaxError):
        leakguard.scan_source("def broken(:\n")


def test_the_datalink_itself_would_fail_the_guard():
    """A sanity check on the guard's strength, and the reason `datalink.py`
    is excluded rather than cleaned: it is *supposed* to contain all of
    this."""
    offenders = leakguard.scan_source(
        (SRC / "datalink.py").read_text(encoding="utf-8"), "datalink.py")
    assert offenders, "the guard cannot even see the one file full of IP code"
