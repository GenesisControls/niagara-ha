"""Find IP addressing in code, ignoring comments and docstrings.

Split out of the test so the guard itself can be tested. The first version of
this lived inline, split each line on `#`, and skipped any line starting with
a quote. It was defeated by the most likely accident of all -- an address on a
continuation line of a list or dict literal, which starts with a quote -- and
it *also* produced false positives on the body lines of a docstring, which do
not start with one. So it missed real leaks and flagged documentation.

The fix is to stop guessing at Python's syntax and use the parser. Comments
come from `tokenize`; docstrings come from `ast`. Everything else is code,
including ordinary string literals -- which is the point, because a hardcoded
address lives in a string, and `f"{host}:{port}"` is a string too.
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from pathlib import Path

#: Things that mean somebody is addressing BACnet by IP above the datalink.
LEAKS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("a BACnet/IP port number", re.compile(r"\b4780\d\b")),
    ("the BACnet port as hex", re.compile(r"\b0xBAC0\b", re.I)),
    ("a dotted-quad IP address", re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")),
    ("a broadcast address", re.compile(r"\bbroadcast_address\b")),
    ("raw socket use", re.compile(r"\bsocket\b")),
    # The composition shapes. These are what the first version of the guard
    # missed, and one of them is the example the datalink's own module
    # docstring uses to explain why the rule exists.
    ("host and port composed into an address",
     re.compile(r"\{[^{}]*\bhost\b[^{}]*\}\s*:\s*\{[^{}]*\bport\b[^{}]*\}")),
    ("host and port formatted into an address",
     re.compile(r"\bhost\b.*%s\s*:\s*%s|%s\s*:\s*%s.*\bport\b")),
    ("name resolution", re.compile(r"\bgethostbyname\b|\binet_[a-z]+\b")),
    ("an ipaddress/netmask computation",
     re.compile(r"\bip_interface\b|\bip_network\b|\bnetmask\b")),
)


def code_lines(source: str) -> list[tuple[int, str]]:
    """Every line's code, with comments and docstrings removed.

    Returns (line number, text) and keeps blank results out of the way.
    Raises SyntaxError if the source does not parse, which is a real failure
    and should not be silently skipped.
    """
    lines = source.splitlines()
    blanked = [list(line) for line in lines]

    def blank(start_row: int, start_col: int, end_row: int, end_col: int) -> None:
        for row in range(start_row, end_row + 1):
            if not 1 <= row <= len(blanked):
                continue
            chars = blanked[row - 1]
            first = start_col if row == start_row else 0
            last = end_col if row == end_row else len(chars)
            for index in range(first, min(last, len(chars))):
                chars[index] = " "

    # Comments, from the tokenizer rather than from splitting on "#", which
    # gets a "#" inside a string wrong in both directions.
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for token in tokens:
            if token.type == tokenize.COMMENT:
                blank(token.start[0], token.start[1], token.end[0], token.end[1])
    except (tokenize.TokenError, IndentationError):
        # Fall through: ast.parse below will raise something more useful.
        pass

    # Docstrings, from the parser. Only a string that *is* a statement in a
    # module, class or function body counts -- an ordinary string literal is
    # code, because that is where a hardcoded address would sit.
    tree = ast.parse(source)
    for node in ast.walk(tree):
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

    return [(number, "".join(chars))
            for number, chars in enumerate(blanked, 1)
            if "".join(chars).strip()]


def scan_source(source: str, label: str = "<source>") -> list[str]:
    """Offending lines in one piece of source, as readable strings."""
    offenders = []
    for number, text in code_lines(source):
        for why, pattern in LEAKS:
            if pattern.search(text):
                offenders.append(f"{label}:{number}: {why}: {text.strip()}")
                break
    return offenders


def scan_paths(paths: list[Path]) -> list[str]:
    offenders: list[str] = []
    for path in paths:
        offenders.extend(
            scan_source(path.read_text(encoding="utf-8"), path.name))
    return offenders
