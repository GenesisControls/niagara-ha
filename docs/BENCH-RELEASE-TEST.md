# Confirming the write path on a real JACE

> **Superseded.** This describes the **oBIX** path. oBIX export is not
> licensed on the target station, so the transport is now BACnet — see
> [DECISION-TRANSPORT.md](DECISION-TRANSPORT.md) and
> [ARCHITECTURE-BACNET.md](ARCHITECTURE-BACNET.md). Retained because it is
> correct for a site where the `obixDriver` `export=true` feature *is*
> licensed.

> One instruction in here is now **actively wrong**: §"The export
> descriptor, with a priority level" says Home Assistant "**cannot ask for
> a level** — that is the safety property the whole design rests on … Do not
> add one." That held for oBIX. BACnet carries the priority in every write,
> so the client must name a level. See [WRITE-PATH.md](WRITE-PATH.md) §0.

The architecture here was decided from the shipped oBIX driver documentation — see
[DECISION.md](DECISION.md) (superseded). This is not an investigation. It is the short
session that pins down **the licence and the request shapes**, so the client
is written against what the station says rather than against a guess.

One JACE, one `NumericWritable`, Workbench, half an hour.

## Why one shape cannot be looked up

The oBIX 1.1 specification **deliberately declines** to define priority
levels and timed overrides. Section 13.1:

> Different control systems handle Point writes using a wide variety of
> semantics. […] The OBIX specification does not attempt to impose a specific
> model on implementers.

What it defines is a single `writePoint` op taking an object with one child
named `value`. Niagara's `set`, `auto` and `override` — and the 16-level
priority array — are **Tridium extensions**, so no specification says what
`override` takes. That is why `obix_client.override_point()` carries the only
unverified body in the module, and why this session exists.

The specification does say how to find out. An `op` declares its input as a
Contract List in its `in` attribute — "a list of one or more URI references
to other OBIX Objects", space separated (section 7.2) — and a contract
definition "is just an OBIX document parsed just like any other OBIX
document". **So the answer is published on the station.** Read the op, follow
its `in` URI, read the named children.

`tools/obix-probe.py` does exactly that and records it. It only reads.

## Workbench setup

Steps 1–5 are the same ones the read-only bridge already needs
([bridge/niagara-ha/DOCS.md](../bridge/niagara-ha/DOCS.md)). **Step 6 is the
one upstream never documents, because upstream never writes.**

1. **Check the licence first, before anything else.** The oBIX *server* needs
   the `obixDriver` feature with `export=true`, plus the `web` feature.
   Platform → licence; look for `obixDriver` and whether `export` is true.

   > Upstream's DOCS.md says "No paid modules or licenses are required."
   > Treat that as describing the client side. If `export=true` is absent,
   > nothing below works and this architecture is off the table **for this
   > host** — which is a finding worth having in ten minutes rather than
   > after an afternoon.

2. **HTTPS on.** Station → Services → WebService → AX Property Sheet → HTTPS
   enabled, port noted.
3. **`Obix Network` driver.** Station → Config → Drivers → New → `Obix
   Network`. Its `Server` slot `Enabled = true`, `Status` reads `{ok}`. The
   lobby answers at `/obix`.
4. **`HTTPBasicScheme`.** Palette → `baja → AuthenticationSchemes →
   WebServicesSchemes → HTTPBasicScheme`, added under Services →
   AuthenticationService → AuthenticationSchemes.
5. **A user that uses it.** Services → UserService, duplicate Admin, rename
   to `obixUser`, set a password, set `AuthenticationSchemeName` to
   `HTTPBasicScheme`.

6. **The export descriptor, with a priority level.** This is the step that
   makes writing possible *and* safe, and it is not the right-click →
   *Actions → Export* that upstream describes.

   On the `ObixNetwork`'s `Exports` folder open **Obix Export Manager**,
   **Discover**, and add the point **at Priority 14**. Confirm the
   descriptor's `Status` is `ok` and not `fault`.

   The level lives on the descriptor, in the station, chosen by whoever
   engineers it. Home Assistant supplies a value and **cannot ask for a
   level** — that is the safety property the whole design rests on, and the
   reason `obix_client` has no level argument anywhere. Do not add one.

### The test point must drive nothing

Make a **new** `NumericWritable` called `BenchSetpoint` in its own folder,
facets °C, range 10–30, and leave its output **wired to nothing**. Drive
`in8` from a constant so there is station logic above Home Assistant to test
against.

Wired to nothing, every probe below is safe on any station, including a live
one: the worst case is a number in a folder changing. Do **not** point this
session at a real equipment point to save five minutes of engineering.

Then deliberately add a second descriptor at **Priority 8** and confirm it
goes **fault**, naming the collision. That guard is load-bearing in the
design; see it work once.

## Record what the station advertises

```powershell
python tools\obix-probe.py --host YOUR-JACE --user obixUser --point /config/Bench/BenchSetpoint
```

Reads only. It dumps the lobby, the About object (the Niagara version
matters — `override` is a vendor extension and could differ between
versions), the descriptor, **every op with its `in` contract followed to the
document that defines it**, the priority array, and the add-on's own
writability verdict. It writes a transcript and scrubs the station address
from it, because that transcript gets pasted into a public repository.

What to look for in it:

| | |
|---|---|
| `auto` present | without it a hold can never be given back on demand, and **the write path must not be used on this station** |
| `override` present, and its `in` contract | the child names and types are the request body |
| `set` present | a plain write at the descriptor's level |
| the priority array | which level is winning, which is how an accepted-but-not-applied write is told from a failed one |

## The four probes

After each, read the point in Workbench and note `out`, its status flags, and
the active level.

**1. A write at level 14 while the station drives level 8.** Expect
*accepted and not applied*: `in14` takes the value, `out` stays on the
station's value, active level 8. **This is the design working**, and the
client must report it as *overruled by the station*, not as a failure.

```powershell
curl -k -u obixUser:PASSWORD -X PUT -H "Content-Type: text/xml" --data-binary "<real val=\"21.5\"/>" https://YOUR-JACE/obix/config/Bench/BenchSetpoint/
```

**2. The same write with level 8 released.** Expect `out` = 21.5, active
level 14.

**3. Release by invoking `auto`.** Expect the level to clear and the point to
fall back. Note that an op is invoked at **its own href**, not its parent's
(specification section 8), and that it takes no argument.

```powershell
curl -k -u obixUser:PASSWORD -X POST -H "Content-Type: text/xml" --data-binary "<obj/>" https://YOUR-JACE/obix/config/Bench/BenchSetpoint/auto/
```

**4. `override` with a duration — the important one.** Expect
`overrideExpiration` to be set, and the point to return to auto after five
minutes **with nobody asking it to**. That is what removes the need for a
dead-man timer in Home Assistant, so it is the probe worth repeating.

Build the body from the contract the probe fetched, not from this line:

```powershell
curl -k -u obixUser:PASSWORD -X POST -H "Content-Type: text/xml" --data-binary "<obj><real name=\"value\" val=\"22.0\"/><reltime name=\"duration\" val=\"PT5M\"/></obj>" https://YOUR-JACE/obix/config/Bench/BenchSetpoint/override/
```

### What is already known about the envelope

Two things are **not** guesses, because this codebase already does them
against production stations in the read path:

- `_create_watch` POSTs a bare `<obj/>` to the `make` op, and
- `_watch_add` POSTs `<obj is="obix:WatchIn"><list name="hrefs">…</list></obj>`.

Both work. So Niagara accepts a **bare input object with named children** —
no `<obj name="in">` wrapper, even though the specification's own examples
show one (section 14.2.4.1). That resolves the envelope.

What remains is the contract's **contents**, and one detail: the working
`_watch_add` call declares its contract with `is="obix:WatchIn"`, while
`override_point()` sends no `is=` at all. If probe 4 fails, **retry it with
`is=` naming the contract URI the op advertised** before concluding anything
about the child names.

And `reltime` maps to `xs:duration` (section 4.3.1.7), so `PT5M` is right.

## Reading the answers

oBIX reports failure as an **`err` element with HTTP 200** (REST binding
2.2): "The 200 status code MUST be used even if the request failed and the
server is returning an err Object as the result." So `curl` exiting 0 and a
200 status mean nothing on their own — read the body. `obix_client` checks
for a root `err` on every GET, PUT and POST, which is why it can tell these
apart.

## Then

Correct `override_point()` from what the probe recorded, and record the
correction here. After that the write path is written against observed
behaviour throughout, per [WRITE-PATH.md](WRITE-PATH.md): never level 1 or 2,
`override`-with-duration by default, `auto` as the release, writability never
inferred, read back and confirm, every write audited, dry-run first, and
**one unit before 224**.
