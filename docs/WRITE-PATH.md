# The write path

Transport-independent. These rules hold whether the write leaves as an oBIX
`PUT`, a BACnet `WriteProperty` or a `BPriorityLevel` call inside a station
module. Pick the transport in [DECISION.md](DECISION.md); obey this either way.

## 1. Writability is never inferred

`writable: true` means "this will accept a write". It does not mean "writing
this is sensible". On the reference station 132 of the 303 writable points were
resettable meter totals — writing `TodaysTotal` corrupts consumption history
and the energy dashboard derived from it.

- A point gains an **Allow writing** flag, off by default, **independent of
  Expose**. Seeing a point and driving it are different decisions and get
  different switches.
- A **pattern backstop** refuses accumulators outright, anchored matching:
  `*Total`, `*Yesterday`, `*ThisMonth`, `*Consumption`. Flag or no flag.
- String metadata (`Name`, `UnitServes`) is never writable from Home
  Assistant. It reports writable because it is an ordinary property, not
  because anyone wants HA renaming plant.

## 2. Priority: never 1, default 8 or 10, always explicit

| Level | Convention |
|---|---|
| 1 | Manual life safety. **Never written from here.** Safety interlocks live above anything HA does. |
| 2 | Automatic life safety |
| 8 | Manual operator — what a person at a panel uses |
| 10 | Niagara's own oBIX export descriptor default |
| 16 | Lowest; the oBIX export object's documented default |

Default to **8**, make it configurable per point, and refuse 1 and 2 in code —
not in documentation. The station's own logic must stay above anything written
from Home Assistant.

## 3. Release is a first-class action, not a footnote

A write at a level holds that level until released. **Every writable entity
ships with a release, and the release is as easy to reach as the write.**

| Transport | Release |
|---|---|
| BACnet | `WriteProperty` of **NULL** at the same priority. Standard, universal. |
| Niagara module | `auto` action at that level, or override-with-duration that Niagara expires itself |
| oBIX | **unproven.** No documented operation. Must be established on hardware before any oBIX write ships. |

If release cannot be proven on a transport, that transport does not get a
write. This is the gate the prior-art project stopped at, and it stopped for a
good reason.

## 4. Dead-man release

Home Assistant restarts, loses network, and gets upgraded. None of those should
leave a building held at operator priority.

A held point returns to auto if Home Assistant stops confirming it. The timer
belongs **on the station side** wherever that is possible — a station-side
dead-man survives the bridge dying, and an external one does not. This is the
strongest single argument for option B in [DECISION.md](DECISION.md).

## 5. Write, read back, confirm

Acceptance is not application. A write at a lower priority than an existing
hold is accepted, returns cleanly, and changes nothing at the output.

- Re-read after writing. Surface a mismatch rather than showing the optimistic
  value.
- Derive a **held at operator priority** binary sensor from the priority array,
  so a card never shows a setpoint as normal while HA is holding it.
- Log every write: point, old value, new value, priority, who asked. A building
  that moves unexpectedly needs an audit trail.

## 6. Prove it small

- A **dry-run mode** that logs what would be written and writes nothing, so
  bindings can be checked against a live station safely.
- **One unit first.** 224 air conditioners is not where to discover the
  priority level was wrong.
- `check_writability` before anything: per point, report whether it is a
  writable type, whether the user has write permission, and what the priority
  array currently holds. On the reference station this alone would have shown
  that zero of 897 HVAC command points could be written at all.

## Entity mapping, once writes exist

| Point | Becomes |
|---|---|
| boolean, writable | `switch` |
| numeric, writable | `number`, with the point's own min/max and precision |
| enum, writable | `select`, from the enum range |
| an `fcu` template's slots | one `climate` — room temp, setpoint, mode, run status |

The prior-art repo already declares `climate` and `fan` features and raises a
clear error on every setter, deliberately, so that HA shows the real data in
native cards. When writes land those setters become real and **no entity id or
attribute name changes** — which makes its read half a good base to build on.
