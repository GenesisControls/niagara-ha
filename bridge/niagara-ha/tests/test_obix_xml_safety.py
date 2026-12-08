"""The station's XML is parsed without expanding entities.

Why this file exists rather than a comment: CPython's own
`xml.etree.ElementTree` refuses an *external* entity, so there is no file
disclosure here and it is easy to conclude the parse is therefore safe. It is
not -- verified on CPython 3.12.10, `ET.fromstring` **expands internal
entities without bound**, so a DOCTYPE with nested entity definitions in an
oBIX response exhausts the add-on's memory.

`test_cpython_would_have_expanded_it` pins that, so if a future CPython
changes and someone wonders whether `defusedxml` is still earning its place,
the answer is a test run rather than an argument.

The parse is the add-on's only trust boundary: every document here arrives
over HTTP from the station, and on a plain `http://` station anything on the
path can supply one.
"""
import ast
import io
import sys
import tokenize
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from obix_client import OBIX_NS, ObixClient, ObixError  # noqa: E402

#: Three levels of nesting -- 1,000 characters, enough to prove expansion
#: happened without writing a test that allocates a gigabyte to fail.
ENTITY_BOMB = """<?xml version="1.0"?>
<!DOCTYPE obj [
 <!ENTITY a "aaaaaaaaaa">
 <!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">
 <!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;">
]>
<obj><str name="x" val="&c;"/></obj>"""

EXTERNAL_ENTITY = """<?xml version="1.0"?>
<!DOCTYPE obj [ <!ENTITY x SYSTEM "file:///etc/passwd"> ]>
<obj><str name="x" val="&x;"/></obj>"""


def test_entity_bomb_is_refused():
    """The real assertion: the add-on's parse path will not expand entities."""
    with pytest.raises(Exception) as caught:
        ObixClient._parse(ENTITY_BOMB)
    # defusedxml's EntitiesForbidden. Matched by name rather than imported,
    # so this test states the behaviour and not the library.
    assert "Entities" in type(caught.value).__name__


def test_cpython_would_have_expanded_it():
    """The reason the test above is not redundant.

    If this ever starts failing because CPython tightened its own parser,
    that is good news and this file can be reconsidered -- but it should be
    a deliberate decision, with the stdlib's behaviour re-measured first.
    """
    root = ET.fromstring(ENTITY_BOMB)
    assert len(root[0].get("val")) == 1000, (
        "CPython no longer expands internal entities; re-examine whether "
        "defusedxml is still needed in obix_client._parse"
    )


def test_external_entity_is_refused():
    """Refused by both parsers, so no file disclosure either way."""
    with pytest.raises(Exception):
        ObixClient._parse(EXTERNAL_ENTITY)


def test_an_ordinary_document_still_parses():
    """Hardening that broke the normal path would be worse than the bug."""
    root = ObixClient._parse(
        f'<obj xmlns="{OBIX_NS}" href="/obix/">'
        f'<real name="SpaceTemp" val="21.5"/>'
        f'</obj>'
    )
    assert root.tag == f"{{{OBIX_NS}}}obj"
    assert root[0].get("val") == "21.5"


def test_an_err_root_still_raises_with_its_display():
    """The `err` check moved into `_parse`; it has to still be there.

    An oBIX error arrives as HTTP 200 with an `err` root -- this is how the
    station reports a permissions problem on the oBIX user, which is the most
    likely first-run failure. A caller that only checked the status code
    would read it as a success.
    """
    with pytest.raises(ObixError, match="Permission denied"):
        ObixClient._parse(f'<err xmlns="{OBIX_NS}" display="Permission denied"/>')


def _code_only(source: str) -> str:
    """`source` with comments and docstrings blanked out."""
    lines = [list(line) for line in source.splitlines()]

    def blank(row0, col0, row1, col1):
        for row in range(row0, row1 + 1):
            if not 1 <= row <= len(lines):
                continue
            chars = lines[row - 1]
            first = col0 if row == row0 else 0
            last = col1 if row == row1 else len(chars)
            for i in range(first, min(last, len(chars))):
                chars[i] = " "

    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            blank(token.start[0], token.start[1], token.end[0], token.end[1])

    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                                 ast.AsyncFunctionDef)):
            continue
        body = getattr(node, "body", None)
        if not body:
            continue
        first = body[0]
        if (isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)):
            blank(first.lineno, first.col_offset,
                  first.end_lineno or first.lineno,
                  first.end_col_offset or 0)

    return chr(10).join("".join(chars) for chars in lines)


def test_every_parse_in_the_client_goes_through_the_helper():
    """No second parse path, now or later.

    The entity fix is only worth anything if it is the only way XML enters
    this module. A new stdlib parse call in a new method would reintroduce
    the bug silently, so this reads the source and fails on one.

    Comments and docstrings are stripped first, which is not fussiness: the
    first version of this test failed on the explanatory comment in
    obix_client.py that names the very call it forbids. A guard that cannot
    tell code from prose about code is a guard that gets deleted.
    """
    source = (SRC / "obix_client.py").read_text(encoding="utf-8")
    code = _code_only(source)
    for forbidden in ("ET.fromstring", "ET.parse", "ET.XMLParser",
                      "minidom.parseString", "minidom.parse"):
        assert forbidden not in code, (
            f"{forbidden} parses the station's XML with the stdlib, which "
            f"expands internal entities. Use ObixClient._parse."
        )
