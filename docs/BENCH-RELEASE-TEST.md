# Bench confirmation

The architecture is decided from the shipped oBIX driver documentation — see [DECISION.md](DECISION.md).
This is no longer an investigation. It is the short bench session that pins down **request shapes and the
licence**, so the Home Assistant client is written against observed behaviour instead of a guess.

One bench JACE, one `NumericWritable`, half an hour.

## Setup

1. **Check the licence first.** The oBIX *server* needs the `obixDriver` feature with `export=true` plus
   the `web` feature. Without it nothing below works and the whole architecture is off the table for that
   host. Do this before anything else.
2 `ObixNetwork` added; `Server` slot `Enabled = true`, `Status` reads `{ok}`. Lobby at `/obix`.
3. `HTTPBasicScheme` under `AuthenticationService → AuthenticationSchemes`; an `obixUser` using it.
4. A `NumericWritable` called `BenchSetpoint`, facets `°C`, range 10–30. Drive `in8` from something — a
   constant is fine — so there is station logic above Home Assistant to test against.
5. On the `ObixNetwork`'s `Exports` folder, open **Obix Export Manager**, click **Discover**, add
   `BenchSetpoint` at **Priority 14**. Confirm the descriptor's `Status` is `ok` and not `fault`.

Then deliberately add a second descriptor at **Priority 8** and confirm it goes **fault** with a reason
naming the collision. That guard is load-bearing in the design; see it work once.

## What to record

Read the export descriptor's own oBIX document and **write down the ops it advertises**:

```powershell
curl -k -u obixUser:PASSWORD https://JACE/obix/config/.../BenchSetpoint/
```

Looking for `set`, `auto`, `override`, and their contracts. Paste the real document into this file — the
client is written from it.

## The four probes

After each, read the point in Workbench and note `out`, its status flags, and the active level.

**1. A write at level 14, with the station driving level 8.** Expect the write to be *accepted and not
applied*: `in14` takes the value, `out` stays on the station's value, active level 8. **This is the design
working**, and the HA client must report it as *overruled by the station*, not as a failure.

```powershell
curl -k -u obixUser:PASSWORD -X PUT -H "Content-Type: text/xml" --data-binary "<real val=\"21.5\"/>" https://JACE/obix/config/.../BenchSetpoint/
```

**2. The same write with level 8 released.** Now expect `out` = 21.5 and active level 14.

**3. Release by invoking `auto`.** Confirm the level clears and the point falls back.

```powershell
curl -k -u obixUser:PASSWORD -X POST -H "Content-Type: text/xml" --data-binary "<obj/>" https://JACE/obix/config/.../BenchSetpoint/auto/
```

**4. `override` with a duration — the important one.** Confirm `overrideExpiration` gets set and the point
returns to auto after five minutes **with nobody asking it to**. This is what removes the need for a
dead-man timer, so it is the probe worth repeating.

```powershell
curl -k -u obixUser:PASSWORD -X POST -H "Content-Type: text/xml" --data-binary "<obj><real name=\"value\" val=\"22.0\"/><reltime name=\"duration\" val=\"PT5M\"/></obj>" https://JACE/obix/config/.../BenchSetpoint/override/
```

The payload shape is a guess at oBIX's encoding of an `obix:obj` with named children. Correct it from the
op's own contract as read above, and record the correction here.

## Then

Fork the prior-art add-on and give its `ObixClient` the write path it never had, per
[WRITE-PATH.md](WRITE-PATH.md): never level 1 or 2, `override`-with-duration by default, `auto` as the
release, writability never inferred, read back and confirm, every write audited, dry-run first, and **one
unit before 224**.
