"""Read a real Niagara station's oBIX export and record what it advertises.

The write path has one thing in it that was never confirmed against hardware:
the body of the `override` operation. That is not a gap in the research --
the oBIX 1.1 specification deliberately does not define it. Section 13.1:
priority levels and timed overrides are left to "additional mixins to handle
special cases", so `override` and `auto` are Niagara's own extensions and no
specification says what they take.

What the specification *does* define is how to find out. An `op` declares its
input as a Contract List in its `in` attribute -- "a list of one or more URI
references to other OBIX Objects" (section 7.2) -- and a contract definition
"is just an OBIX document parsed just like any other OBIX document". So the
answer is on the station: read the op, follow its `in` URI, read the named
children.

This does that, and records everything to a transcript, so the client is
written from the station's own answer instead of a guess.

READS ONLY. There is no write option and there should not be: the four
probes that do write are four curl commands in docs/BENCH-RELEASE-TEST.md,
where each one is read and run deliberately, one at a time, against a point
you have confirmed drives nothing. A tool that could write would be run
against the wrong point eventually.

    python obix-probe.py --host 192.0.2.10 --user obixUser \
        --point /config/Bench/BenchSetpoint

    python obix-probe.py --host 192.0.2.10 --user obixUser --lobby-only

The password is read from the NIAGARA_PASSWORD environment variable, or
prompted for. It is never written to the transcript.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
# Both XML parses here are defused. The documents come from a station over
# the network, and CPython's own parsers expand internal entities without
# bound -- see the note in bridge/niagara-ha/src/obix_client.py. This script
# imports obix_client below, so defusedxml is already a hard requirement.
import defusedxml.minidom as minidom
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse

SRC = Path(__file__).resolve().parents[1] / "bridge" / "niagara-ha" / "src"
sys.path.insert(0, str(SRC))

OBIX_NS = "http://obix.org/ns/schema/1.0"

class Transcript:
    """Everything printed, also kept for the record."""

    def __init__(self, path: Path | None):
        self.path = path
        self.lines: list[str] = []

    def __call__(self, text: str = "") -> None:
        print(text, flush=True)
        self.lines.append(text)

    def rule(self, title: str) -> None:
        self("")
        self("=" * 72)
        self(title)
        self("=" * 72)

    def save(self) -> None:
        if self.path is None:
            return
        self.path.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
        print(f"\ntranscript written to {self.path}")


def pretty(xml_text: str) -> str:
    """Indented XML, or the original if it will not parse.

    A station that answers with something unparseable is itself the finding,
    so this must never raise.
    """
    try:
        parsed = minidom.parseString(xml_text)
    except Exception:
        return xml_text.strip()
    out = parsed.toprettyxml(indent="  ")
    # minidom leaves a blank line per element; drop them.
    return "\n".join(line for line in out.split("\n") if line.strip())


class Probe:
    def __init__(self, client, say: Transcript):
        self.client = client
        self.say = say
        self.base = client._base_url.rstrip("/")
        self.root = self.base.rsplit("/obix", 1)[0]

    # -- raw reads -----------------------------------------------------

    def get_raw(self, url: str) -> tuple[int, str]:
        """GET a URL and return the status and body, without interpreting it.

        Deliberately not the client's `_get`: that parses, and raises on an
        `err` element. Here the err document IS the thing worth recording --
        oBIX returns errors with HTTP 200 and an `<err>` body, so a status
        code alone says nothing.
        """
        try:
            resp = self.client._session.get(url, timeout=30)
        except Exception as err:
            self.say(f"  REQUEST FAILED: {type(err).__name__}: {err}")
            return 0, ""
        return resp.status_code, resp.text

    def show(self, label: str, url: str, fallback: str = "") -> str:
        """GET and record. `fallback` is tried if the first URL 404s.

        This runs once, on somebody's station, and a wrong guess at a path
        costs a whole round trip through a person. So where there are two
        plausible spellings, try both rather than reporting "not found".
        """
        self.say("")
        self.say(f"--- {label}")
        self.say(f"GET {url}")
        status, body = self.get_raw(url)
        if status == 404 and fallback and fallback != url:
            self.say(f"HTTP 404; trying {fallback}")
            status, body = self.get_raw(fallback)
            self.say(f"GET {fallback}")
        if not body:
            return ""
        self.say(f"HTTP {status}, {len(body)} bytes")
        if "<err" in body:
            self.say("  NOTE: the station answered with an err element. "
                     "oBIX reports failures this way at HTTP 200, so the "
                     "status code above may well be 200.")
        self.say(pretty(body))
        return body

    def op_url(self, point_path: str, href: str) -> str:
        """The absolute URL of an op, from the href it advertises.

        The client's resolver returns a path relative to the oBIX mount
        point, having stripped the `/obix` prefix -- which is what its own
        `_post` then adds back. Anything already absolute is left alone, as
        an op can be advertised on another host.
        """
        if not href:
            return ""
        resolved = self.client._resolve_op_href(point_path, href)
        if resolved.startswith(("http://", "https://")):
            return resolved
        return self.base + ("" if resolved.startswith("/") else "/") + resolved

    # -- contract following --------------------------------------------

    def resolve_contract_uri(self, uri: str, op_url: str) -> str | None:
        """Where to GET a contract named in an `in` or `out` attribute.

        Section 7.2 allows "an absolute URI, Server relative, or even a
        fragment reference". A `obix:` prefixed name is a standard contract
        defined in the specification itself and is not on the station, so
        there is nothing to fetch.
        """
        uri = uri.strip()
        if not uri:
            return None
        if uri.startswith("obix:"):
            return None
        if uri.startswith("#"):
            return None
        if uri.startswith(("http://", "https://")):
            return uri
        if uri.startswith("/"):
            # "Server relative" means relative to the server root, so this is
            # the literal reading. A station that advertises /def/... without
            # its /obix mount point would need the fallback in `show`.
            return self.root + uri
        return urljoin(op_url if op_url.endswith("/") else op_url + "/", uri)

    def contract_fallback(self, uri: str) -> str:
        """The other plausible spelling of a server-relative contract URI."""
        uri = uri.strip()
        if not uri.startswith("/"):
            return ""
        if uri.startswith("/obix/"):
            return self.root + uri[len("/obix"):]
        return self.base + uri

    def follow_contracts(self, attr: str, value: str, op_url: str) -> None:
        """Read every contract a Contract List names.

        The list is space separated (section 7.2), and more than one is
        legal: section 7.6.2 merges them. For the override body, the names
        and types of the children in these documents ARE the answer.
        """
        standard, fetched = [], 0
        for uri in value.split():
            target = self.resolve_contract_uri(uri, op_url)
            if target is None:
                standard.append(uri)
                continue
            self.show(f"contract {attr}={uri}", target,
                      fallback=self.contract_fallback(uri))
            fetched += 1
        if standard:
            self.say("")
            self.say(f"  {attr} also names standard contracts, defined in the "
                     f"oBIX specification rather than on the station: "
                     f"{', '.join(standard)}")
        if not fetched and not standard:
            self.say(f"  {attr} named nothing fetchable.")

    # -- the parts -----------------------------------------------------

    def lobby(self) -> None:
        self.say.rule("The lobby")
        self.say("What the oBIX server offers at all. An empty or missing "
                 "lobby means the server half is not running or not "
                 "licensed, and nothing below can work.")
        self.show("lobby", self.base + "/")

    def about(self) -> None:
        self.say.rule("About")
        self.say("Station and Niagara version, which is worth having in the "
                 "record: the override contract is a vendor extension and "
                 "could differ between versions.")
        self.show("about", self.base + "/about/")

    def descriptor(self, path: str) -> str:
        self.say.rule(f"The point: {path}")
        self.say("The export descriptor's own document. Every op it "
                 "advertises is a capability the client can rely on; "
                 "anything absent is one it must not assume.")
        return self.show("point", self.base + path)

    def ops(self, path: str, raw: str) -> dict[str, str]:
        """Every op the point advertises, with its contracts followed."""
        from defusedxml import ElementTree as ET

        self.say.rule("Operations, and what each one takes")
        try:
            root = ET.fromstring(raw)
        except Exception as err:
            self.say(f"could not parse the point document: {err}")
            return {}

        found: dict[str, str] = {}
        for elem in root.findall(f"./{{{OBIX_NS}}}op"):
            name = elem.get("name") or "(unnamed)"
            href = elem.get("href") or ""
            in_c = elem.get("in") or ""
            out_c = elem.get("out") or ""
            found[name] = href

            self.say("")
            self.say("-" * 72)
            self.say(f"op {name!r}")
            self.say(f"  href = {href!r}")
            self.say(f"  in   = {in_c!r}")
            self.say(f"  out  = {out_c!r}")

            op_url = self.op_url(path, href)
            if in_c:
                self.follow_contracts("in", in_c, op_url)
            else:
                self.say("  declares no `in`, so it takes obix:Nil -- "
                         "invoke it with a bare <obj/>.")

        if not found:
            self.say("")
            self.say("NO OPS AT ALL. If `auto` is missing, this station "
                     "cannot release what the bridge holds, and the write "
                     "path must not be used on it.")
        else:
            self.say("")
            self.say(f"ops advertised: {', '.join(sorted(found))}")
            for needed, why in (
                ("auto", "the release path -- without it a hold cannot be "
                         "given back except by waiting for an expiry"),
                ("override", "the timed hold the design prefers, so a hold "
                             "survives Home Assistant restarting"),
                ("set", "a plain write at the descriptor's level"),
            ):
                mark = "yes" if needed in found else "NO"
                self.say(f"  {needed:9} {mark:3}  {why}")
        return found

    def priority(self, path: str) -> dict:
        self.say.rule("The priority array")
        self.say("Which input holds what, and so which level is winning. "
                 "This is what tells an accepted-but-not-applied write "
                 "apart from a failed one.")
        try:
            array = self.client.read_priority_array(path)
        except Exception as err:
            self.say(f"could not read it: {type(err).__name__}: {err}")
            return {}
        for key, value in sorted(array.items(), key=lambda kv: str(kv[0])):
            self.say(f"  {key} = {value!r}")
        return array

    def writability(self, path: str) -> dict:
        self.say.rule("What the add-on makes of it")
        self.say("The same probe the add-on's /api/write/probe runs, so this "
                 "is the add-on's own verdict rather than a second opinion.")
        try:
            verdict = self.client.probe_writability(path)
        except Exception as err:
            self.say(f"probe failed: {type(err).__name__}: {err}")
            return {}
        for key in sorted(verdict):
            self.say(f"  {key} = {verdict[key]!r}")
        return verdict


def build_client(args, password: str):
    from obix_client import ObixClient

    return ObixClient(
        host=args.host,
        username=args.user,
        password=password,
        port=args.port,
        use_https=not args.http,
        verify_ssl=args.verify_ssl,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Record what a Niagara oBIX export advertises. Issues "
                    "GETs only: it cannot change a station.")
    parser.add_argument("--host", required=True,
                        help="station address (not written to the transcript)")
    parser.add_argument("--user", required=True)
    parser.add_argument("--port", type=int, default=443)
    parser.add_argument("--http", action="store_true",
                        help="plain HTTP instead of HTTPS")
    parser.add_argument("--verify-ssl", action="store_true",
                        help="verify the certificate (off by default, as "
                             "stations usually carry a self-signed one)")
    parser.add_argument("--point", default="",
                        help="oBIX path of the exported point to examine, "
                             "e.g. /config/Bench/BenchSetpoint")
    parser.add_argument("--lobby-only", action="store_true",
                        help="just prove the server is up and licensed")
    parser.add_argument("--transcript", default="",
                        help="where to save the record (default: "
                             "obix-probe-<timestamp>.txt beside this script)")
    args = parser.parse_args()

    if not args.lobby_only and not args.point:
        parser.error("give --point, or --lobby-only")

    password = os.environ.get("NIAGARA_PASSWORD") or getpass.getpass(
        f"password for {args.user}: ")
    if not password:
        print("no password given", file=sys.stderr)
        return 2

    if args.transcript:
        path = Path(args.transcript)
    else:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = Path(__file__).resolve().parent / f"obix-probe-{stamp}.txt"

    say = Transcript(path)
    say("Niagara oBIX probe -- reading only")
    say(f"when:  {datetime.now().isoformat(timespec='seconds')}")
    # The host is deliberately not recorded: this transcript gets pasted into
    # a public repository, and the station address is site detail.
    say(f"host:  {urlparse('//' + args.host).hostname or args.host!r} "
        f"(recorded as REDACTED below)")
    say("")
    say("NOTE: nothing in this run writes to the station.")

    try:
        client = build_client(args, password)
    except Exception as err:
        say(f"could not build a client: {type(err).__name__}: {err}")
        say.save()
        return 1

    probe = Probe(client, say)
    try:
        probe.lobby()
        probe.about()
        if not args.lobby_only:
            raw = probe.descriptor(args.point)
            if raw:
                probe.ops(args.point, raw)
                probe.priority(args.point)
                probe.writability(args.point)

        say.rule("What to do with this")
        say("Send the transcript. The `in` contract of the `override` op is "
            "the one thing the client was written against a guess, and "
            "these documents settle it.")
        say("")
        say("Before pasting it anywhere public, check it for site detail: "
            "station name, point paths, and anything in the About document.")
    finally:
        try:
            client.close()
        except Exception:
            pass
        # Scrub the host from the record, wherever it reached it.
        say.lines = [line.replace(args.host, "REDACTED") for line in say.lines]
        say.save()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
