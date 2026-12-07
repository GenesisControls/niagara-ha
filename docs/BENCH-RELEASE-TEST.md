# Bench test: can oBIX release what it holds?

**This is the first thing to do, and it decides the architecture.** One bench JACE, one writable point, an
afternoon. Until it is answered, building either bridge is guessing.

The question is not "can oBIX write" — adding export descriptors settles that. The question is
**"can an oBIX client give a point back"**, because a transport that cannot release does not get a write.

## Setup

1. Station with the oBIX servlet reachable: WebService HTTPS on, `HTTPBasicScheme` added under
   `AuthenticationService → AuthenticationSchemes`, an `obixUser` using that scheme.
2. One `NumericWritable` in the station, not linked to anything, facets `°C`, range say 10–30. Call it
   `BenchSetpoint`.
3. Add an **oBIX export descriptor** for it from the `obixDriver` palette, priority **10**, and give
   `obixUser` write permission on its category.

   *Open question to settle while doing this:* what the descriptor type is called in the 4.15 palette and
   where it is added. The shipped jars carry `BObixExport` with an op
   `new BObixOp("write", "obix:WritePointIn", "obix:Point")` and a `priority` property defaulting to
   `level_10`, with only `none` disallowed — so the type exists; its placement in Workbench is what this
   step confirms. Record the answer here, because every later doc depends on it.

## What to record

Read the descriptor's own oBIX document first and **write down what operations it advertises**:

```powershell
curl -k -u obixUser:PASSWORD https://JACE/obix/config/.../BenchSetpoint/
```

Specifically: is there an `op` named `auto`, `override`, `emergencyAuto`, or only `write`/`set`? That single
answer is most of the test.

## The four probes

Run them in order. After each, read the point back in Workbench and note `out`, its status flags, and
`getActiveLevel()`.

### 1. Does a write land, and at which level?

```powershell
curl -k -u obixUser:PASSWORD -X PUT -H "Content-Type: text/xml" --data-binary "<real val=\"21.5\"/>" https://JACE/obix/config/.../BenchSetpoint/
```

Expect `out` = 21.5, status `{overridden}`, active level 10. If the level is not 10, the descriptor's
`priority` is not doing what the engineering notes say and nothing below is meaningful yet.

### 2. Can the hold be released by invoking `auto`?

Only if step 0 showed an `auto` op. oBIX `POST` invokes:

```powershell
curl -k -u obixUser:PASSWORD -X POST -H "Content-Type: text/xml" --data-binary "<obj/>" https://JACE/obix/config/.../BenchSetpoint/auto/
```

Expect `in10` to go null and the active level to fall back to whatever was below it. **If this works, the
oBIX export-table bridge is the answer and the module is optional.**

### 3. Does `override` with a duration self-expire?

`BOverride` carries a `duration`, and `BNumericOverride(BRelTime, double)` is a real constructor — so if the
descriptor advertises `override`, Niagara expires the hold on its own and the dead-man problem mostly
dissolves:

```powershell
curl -k -u obixUser:PASSWORD -X POST -H "Content-Type: text/xml" --data-binary "<obj><real name=\"value\" val=\"22.0\"/><reltime name=\"duration\" val=\"PT5M\"/></obj>" https://JACE/obix/config/.../BenchSetpoint/override/
```

Watch `overrideExpiration` get set, and confirm the point returns to auto after five minutes **without
anyone asking it to**. This is the single most valuable result in the whole test: a hold that expires by
itself is a hold that survives Home Assistant being upgraded.

The payload shape here is a guess at oBIX's encoding of an `obix:obj` with named children — correct it to
whatever the descriptor's own contract says.

### 4. What does a null write do?

```powershell
curl -k -u obixUser:PASSWORD -X PUT -H "Content-Type: text/xml" --data-binary "<real val=\"0\" null=\"true\"/>" https://JACE/obix/config/.../BenchSetpoint/
```

Three possible answers, all useful: the level releases (good — a second release route), the point takes 0
(dangerous — note it loudly, a bridge must never send this), or an error (fine).

## How to read the result

| Outcome | What to build |
|---|---|
| Probe 2 or 3 works | **oBIX export-table bridge.** No module, no BACnet, works on customer stations. Prefer 3 — self-expiring holds. |
| Neither works | The station must participate in release anyway. Then a signed Genesis module is less work than a release point per device, and strictly better: query-based discovery, push, any level, native release, and a **station-side dead-man**. |
| Probe 1 doesn't even land at level 10 | Stop. The descriptor's priority is not understood yet, and nothing else can be interpreted. |

## Before touching a real building

Whatever the outcome, the rules in [WRITE-PATH.md](WRITE-PATH.md) apply: writability never inferred, never
level 1 or 2, release as reachable as the write, read back and confirm, every write audited, dry-run first,
and **one unit before 224**.
