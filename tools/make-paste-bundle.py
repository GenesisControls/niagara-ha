"""Turn the zip into something you can paste into a web terminal.

The Terminal & SSH add-on's web terminal has no upload button, and scp needs
SSH configured on the add-on, which many installs never turn on. Pasting is
the one route that needs nothing set up at all.

The output is a plain text file: open it, select all, copy, paste into the
terminal. It rebuilds the zip from base64 and checks it against the digest of
the original, so a paste that got truncated or mangled is caught there rather
than becoming a half-written integration.

Written in chunks rather than one enormous line because terminals and
clipboards both have limits, and a chunked paste that fails fails visibly.
"""

from __future__ import annotations

import base64
import hashlib
import pathlib
import sys

CHUNK = 12000  # base64 characters per line; comfortably under terminal limits


def main(zip_path: str, out_path: str) -> int:
    src = pathlib.Path(zip_path)
    if not src.is_file():
        print(f"no zip at {src}", file=sys.stderr)
        return 1

    raw = src.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    encoded = base64.b64encode(raw).decode("ascii")
    chunks = [encoded[i:i + CHUNK] for i in range(0, len(encoded), CHUNK)]

    lines = [
        "# Paste this whole file into the Terminal & SSH add-on's web terminal.",
        "# It rebuilds niagara-write.1.zip in /config and verifies it.",
        "# Nothing is installed by this; run install-niagara-write.sh after.",
        "",
        "rm -f /config/nz.b64 /config/niagara-write.1.zip",
    ]
    for n, chunk in enumerate(chunks, 1):
        lines.append(f"printf '%s' '{chunk}' >> /config/nz.b64   # {n}/{len(chunks)}")

    lines += [
        "",
        "base64 -d /config/nz.b64 > /config/niagara-write.1.zip && rm /config/nz.b64",
        "",
        "# The paste is only good if this prints OK.",
        f'test "$(sha256sum /config/niagara-write.1.zip | cut -d" " -f1)" = "{digest}" \\',
        '  && echo "OK - zip rebuilt intact" \\',
        '  || echo "BAD - the paste did not come through cleanly; start again"',
        "",
    ]

    out = pathlib.Path(out_path)
    out.write_text("\n".join(lines), encoding="ascii", newline="\n")
    print(f"{out}  {out.stat().st_size // 1024} KiB  {len(chunks)} chunks")
    print(f"sha256 of the zip: {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:3]))
