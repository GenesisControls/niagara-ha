"""Tests for a point's engineered range, end to end through the add-on.

The range exists for one reason: a Home Assistant `number` entity with no
bounds offers 0-100, which is wrong for every temperature setpoint in a
building and inviting for a chilled water setpoint that tops out at 12. So
the station's own min and max are read, stored, and handed to the integration.

The first test here is the one that found a real bug: the facets regex was
written through a shell heredoc that turned `\\b` into a literal backspace
byte, so the pattern could never match anything and every point silently
reported no range.
"""

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import obix_client  # noqa: E402
import point_manager  # noqa: E402


# ── Reading the range off a point ────────────────────────────────────────────

def test_the_facets_pattern_is_what_we_think_it_is():
    """Pinned as text, because this is how the bug hid.

    A corrupted character class still compiles and still searches; it just
    never matches. Nothing downstream could tell that apart from a station
    that reports no ranges, which is a perfectly ordinary thing for a station
    to do — so the pattern itself is asserted.
    """
    for pattern in (obix_client._FACET_MIN_RE, obix_client._FACET_MAX_RE):
        assert all(ord(ch) >= 32 for ch in pattern.pattern), (
            f"control byte in {pattern.pattern!r}"
        )


def test_a_range_is_read_from_the_facets():
    assert obix_client._range_from_facets(
        "units=u:celsius|min=d:10.0|max=d:30.0|precision=i:1"
    ) == (10.0, 30.0)


def test_an_integer_facet_range_is_read_too():
    assert obix_client._range_from_facets("min=i:0|max=i:100") == (0.0, 100.0)


def test_a_point_with_no_range_facets_reports_none():
    assert obix_client._range_from_facets("units=u:percent") == (None, None)
    assert obix_client._range_from_facets("") == (None, None)


def test_the_float32_limits_are_not_a_range():
    """Niagara writes an unbounded facet as the float32 limits. A number box
    spanning 3.4e38 is no more useful than none at all and looks like a bug.
    """
    assert obix_client._range_from_facets(
        "min=d:-3.4028234663852886E38|max=d:3.4028234663852886E38"
    ) == (None, None)


def test_an_exponent_is_not_truncated_at_the_e():
    """The bug this guards against is subtle: stopping the match before the
    `E` reads 3.4028234663852886E38 as 3.4, which passes the sentinel check
    and is then offered as a real maximum. A setpoint bounded at 3.4 would
    look deliberate.
    """
    assert obix_client._float_or_none("3.4028234663852886E38") is None
    low, high = obix_client._range_from_facets("min=d:1.5e2|max=d:2.5e2")
    assert (low, high) == (150.0, 250.0)


def test_a_key_ending_in_min_is_not_mistaken_for_min():
    """`admin=d:1` contains "min=d:1"."""
    assert obix_client._range_from_facets("admin=d:1|xmax=d:7") == (None, None)


@pytest.mark.parametrize("raw", [None, "", "none", "null", "abc"])
def test_a_bound_that_is_not_a_number_is_no_bound(raw):
    assert obix_client._float_or_none(raw) is None


# ── Storing it ───────────────────────────────────────────────────────────────

def test_a_range_survives_a_round_trip_through_points_yaml():
    entries = [{
        "path": "/Station1/AHU1/Setpoint", "name": "Setpoint",
        "type": "numeric", "minimum": 16.0, "maximum": 26.0,
        "enabled": True, "writable": True,
    }]
    text = point_manager.fast_dump_points(entries)
    assert "minimum: 16.0" in text
    assert "maximum: 26.0" in text

    parsed: dict = {}
    for line in text.splitlines():
        stripped = line.lstrip("- ").strip()
        if stripped.startswith(("minimum:", "maximum:")):
            point_manager._parse_kv(stripped, parsed)
    assert parsed == {"minimum": 16.0, "maximum": 26.0}


def test_a_bound_is_read_back_as_a_number_not_a_string():
    """A number entity given a bound of the string "26.0" raises inside Home
    Assistant rather than here, which is a long way from the cause."""
    parsed: dict = {}
    point_manager._parse_kv("minimum: 16.0", parsed)
    assert isinstance(parsed["minimum"], float)


def test_a_corrupt_bound_in_the_file_becomes_none_not_a_crash():
    parsed: dict = {}
    point_manager._parse_kv("maximum: abc", parsed)
    assert parsed["maximum"] is None


def test_a_negative_bound_round_trips():
    """An outside air temperature setpoint in a Canadian winter."""
    parsed: dict = {}
    point_manager._parse_kv("minimum: -40.0", parsed)
    assert parsed["minimum"] == -40.0


def test_the_bounds_are_stored_before_the_write_policy():
    """Only so the file reads in a sensible order: what the point is, then
    what we are allowed to do to it."""
    order = point_manager._ENTRY_KEY_ORDER
    assert order.index("minimum") < order.index("allow_write")
    assert order.index("maximum") < order.index("write_level")
