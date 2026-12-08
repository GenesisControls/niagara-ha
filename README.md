# Niagara ↔ Home Assistant — two-way connection

Drive a Tridium Niagara 4 station from Home Assistant, not just watch it.

**Architecture decided: BACnet.** Home Assistant acts as both a BACnet
*client* (discovering, reading and writing the station) and a BACnet *server*
(publishing Home Assistant entities as BACnet objects for anything else to
read). BACnet/IP today, BACnet/SC when the Python library supports it.

See [docs/DECISION-TRANSPORT.md](docs/DECISION-TRANSPORT.md) for why, and
[docs/ARCHITECTURE-BACNET.md](docs/ARCHITECTURE-BACNET.md) for how.

> The project previously used **oBIX**, and most of the code in this
> repository is still that. oBIX export turned out not to be licensed on the
> target station, which is dispositive, so the transport changed.
> [docs/DECISION.md](docs/DECISION.md) records the oBIX design and is
> **superseded**.

## Where this actually is

Read this before anything else in the repository, because the file count is
misleading — most of it is the path that was abandoned.

| Part | State |
|---|---|
| oBIX bridge and Home Assistant integration (`bridge/`) | Complete and tested, **but not the route any more** |
| BACnet datalink layer (`bacnet/`) | **Working.** BACnet/IP in normal, foreign-device and BBMD modes |
| BACnet client (discover, read, write, COV) | Not started |
| BACnet server (publish HA entities as objects) | Not started |
| Niagara station module (`GenesisHaBridge/`) | A single type declaration. Builds; does nothing yet |
| Schedules, histories, alarm recipients | Requested, under evaluation |
| End-to-end on the target controller | **Never run** |

## Security, up front

BACnet/IP has **no authentication and no encryption**. Any host on the subnet
can write any commandable object at any priority, including the life-safety
levels. The write rules in this project protect against *our own bugs*; they
are not a security control.

**The BACnet/IP segment is a trust boundary and has to be treated as one.**
BACnet/SC would add TLS 1.3 and per-node certificates, and is the intended
target — but it is not usable from Python yet, and the controllers in the
building do not speak it. See
[docs/ARCHITECTURE-BACNET.md](docs/ARCHITECTURE-BACNET.md).

## How it works

A BACnet object that can be commanded has a **16-level priority array**. A
client writes a value at a priority; the highest priority with a value wins;
writing Null at a priority releases it.

The safety story is one number: **give Home Assistant a level below the
station's own logic** (station at 8, Home Assistant at 14–15). Then the station
always wins, and a hold Home Assistant forgot to release cannot break the
building.

One thing is genuinely worse than under oBIX, and it matters enough to say here
rather than four files deep. Under oBIX the *station* chose the priority level,
on an export descriptor, and Home Assistant had no way to ask for one — so no
client bug could write to the wrong level. **BACnet carries the priority in
every write, so the client chooses.** The level is now only as safe as this
code: levels 1 and 2 are refused in code on every path, the configured level is
the only one written, and the priority array is read back to confirm which
level is actually winning. [docs/WRITE-PATH.md](docs/WRITE-PATH.md) §0.

BACnet also has **no self-expiring hold**. oBIX's `override` carried a duration
and the station released it by itself. A BACnet priority holds until something
writes Null, so a hold has to be expired by a refresh interval or a station
watchdog instead — which is the one thing the pivot re-opened for the station
module.

## Plan

| Step | Where |
|---|---|
| 0. Transport: oBIX or BACnet | [docs/DECISION-TRANSPORT.md](docs/DECISION-TRANSPORT.md) — **BACnet** |
| 1. BACnet architecture and the BACnet/SC seam | [docs/ARCHITECTURE-BACNET.md](docs/ARCHITECTURE-BACNET.md) — datalink **done** |
| 2. Rules every write obeys | [docs/WRITE-PATH.md](docs/WRITE-PATH.md) |
| 3. BACnet client: discover, read, write at a priority, relinquish | not started |
| 4. BACnet server: publish HA entities as objects, COV | not started |
| 5. Write-capable Home Assistant entities | [docs/ENTITIES.md](docs/ENTITIES.md) — shape **done**, data source to swap |

### Archived — the oBIX path

Kept because it works and because a site with an `obixDriver` `export=true`
licence could still use it. None of it is the current route.

| | |
|---|---|
| Bench confirmation on a JACE | [docs/BENCH-RELEASE-TEST.md](docs/BENCH-RELEASE-TEST.md) |
| The oBIX fork and its write path | `bridge/` |
| The write API | [docs/API.md](docs/API.md) |
| Installing the integration | [docs/INSTALL-PRODUCTION.md](docs/INSTALL-PRODUCTION.md) |

## Running the tests

```powershell
python -m pytest bacnet/tests bridge/niagara-ha/tests -q
```

832 pass, 9 fail. The 9 are Windows-only: the add-on opens files without an
explicit encoding, so on a non-UTF-8 console a `°C` unit does not match. They
pass on Linux, which is where the add-on runs, and CI is the authoritative run.
They predate this fork and are recorded as the baseline in
[bridge/UPSTREAM.md](bridge/UPSTREAM.md).

The BACnet datalink tests open real UDP sockets, bound to `127.0.0.1` on ports
in the 47820–47829 range. They touch no network and cannot reach a real BACnet
device.

The installer has its own suite, 70 checks, most about the cases where it must
refuse:

```powershell
sh tools/test-install.sh tools/install-niagara-write.sh dist/niagara-write.1.zip
```

## Diagnostics

The integration raises Home Assistant **repair issues** rather than only
logging, because a building that reports the wrong number quietly is worse
than one that complains. Each repair's "Learn more" links here.

| Repair | What it means |
|---|---|
| **version drift** | The add-on and the integration are not the same version. They share a REST contract, so a mismatch can mean a write is accepted by one and not understood by the other. Update both. |
| **decreasing totals** | A meter total went *down*. Either the point was written to (which is why accumulators are refused on the write path) or the station reset it. Long-term statistics derived from it are now wrong. |
| **resetting totals** | A total returned to zero. Same consequence; usually a station-side reset rather than a write. |
| **energy ineligible** | A point was offered to the Energy dashboard but does not meet its requirements -- usually a unit that is not an energy unit, or a total that is not monotonic. |
| **statistics unit conflict** | The unit recorded in long-term statistics differs from the unit the point now reports. Home Assistant will not merge the two, so the history would silently change meaning. |

The underlying rule behind the first three: **accumulators are never
writable.** On the prior-art reference station 132 of 303 writable points were
resettable meter totals, and writing one corrupts every statistic derived from
it. See [docs/WRITE-PATH.md](docs/WRITE-PATH.md) §4.

## Prior art — the thing that was forked

[`rellis-erigon/Niagara--HA`](https://github.com/rellis-erigon/Niagara--HA)
(MIT, v3.34.0) is a mature oBIX **read** bridge: an HA add-on that walks the
oBIX tree, holds oBIX Watches, imports trend logs into long-term statistics,
reads the alarm console, and a thin HA custom component in front of it.

It is read-only by explicit decision (`PLAN-TWO-WAY.md`, 2026-10-07) — and its
reasoning was sound for the architecture it assumed: a hold *above* the
station's logic. At level 14 the hazard does not arise, which is what reopened
the question.

Its `climate` and `fan` entities already declare their features and raise a
clear error on every setter, deliberately, so **when writes land no entity id
or attribute name changes.** That is what made its read half worth forking, and
it is still true with BACnet underneath.

Its original MIT notice is retained at [bridge/LICENSE](bridge/LICENSE), and
[bridge/UPSTREAM.md](bridge/UPSTREAM.md) records the fork point and what
changed.

## This repository

| Path | What it is |
|---|---|
| `bacnet/` | The current direction. The datalink seam, and the BACnet client and server to come |
| `docs/` | The decisions, the write rules, the architecture |
| `bridge/` | Fork of the upstream oBIX read bridge, with a write path added. **Archived path** |
| `GenesisHaBridge/` | A Niagara station module. One type declaration so far |
| `tools/` | oBIX-era probe and installer scripts |

`GenesisHaBridge` was the station-side option, needed for a station-side
dead-man release. The oBIX design did not need it, because `override`-with-
duration expired itself. **BACnet has no timed override, so that question is
open again** — a per-point station watchdog is one of the two ways to stop a
hold lasting forever.

## Licence

MIT — see [LICENSE](LICENSE). `bridge/` is a fork of
[`rellis-erigon/Niagara--HA`](https://github.com/rellis-erigon/Niagara--HA),
also MIT, whose original copyright notice is retained at
[bridge/LICENSE](bridge/LICENSE).

No Tridium Niagara software is included or redistributed here. The Niagara
module compiles against jars from a local Niagara installation, which are
proprietary and deliberately not committed.

## Building the Niagara module

It is a standalone Niagara build, deliberately not a folder inside `jace-modules`, so a build here can never
bump `GenesisControls`' build number or overwrite its jar. Same conventions: version read from
`niagara_home`, build number per target, unsigned twin for production signing, no-auto-install guard.

```powershell
.\gradlew :GenesisHaBridge-rt:jar
```

Jars land in `GenesisHaBridge/out/<version>/` — `dev-signed/`, `unsigned/`, and an empty `signed/` for the
GENESISC-signed artifact. Nothing is installed automatically.
