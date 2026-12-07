# The write path

For the architecture in [DECISION.md](DECISION.md): stock `obixDriver` export table, Home Assistant as an
oBIX client, no Niagara module.

## 1. Priority: below the station's own logic

**This section said "default to 8, the manual operator level" in its first draft. That was wrong**, and
wrong in the dangerous direction. Level 8 is where a station's own operator logic tends to live, and the
whole point of the arrangement below is that Home Assistant sits *under* the station, not beside it.

| Level | Who |
|---|---|
| 1–2 | Life safety. **Never Home Assistant.** |
| 8 | Manual operator — typically the station's own |
| 10 | The oBIX export descriptor's own default |
| **14–15** | **Home Assistant.** Below anything that runs the building. |
| 16 / fallback | Last resort |

Why this is the whole safety story: `PLAN-TWO-WAY.md` refused two-way because a forgotten hold would stop
the station's schedule working. At level 14 a forgotten hold **cannot** — everything above it still wins,
and Home Assistant only takes effect when nothing above it is driving. The hazard becomes a drop-down.

Two station-side guards come free and should be relied on rather than reimplemented:

- The export descriptor creates a **link nub**, so Framework logic cannot contend for Home Assistant's
  input.
- Niagara puts the export in **fault** if that level is already linked, so the configuration cannot
  silently steal the schedule's level.

Refuse levels 1 and 2 in the client regardless — in code, not in documentation.

## 2. Prefer a hold that expires itself

Three write targets, in order of preference:

| Target | Behaviour | Use when |
|---|---|---|
| **`override` op with a `duration`** | Niagara expires it by itself | **Default.** Survives HA being restarted, upgraded or disconnected. |
| the reserved priority input | holds until released | A value that should persist, e.g. an occupancy setpoint |
| `set` → the point's **Fallback** | applies only when all 16 inputs are null | A value the station should always be able to overrule |

`override`-with-duration removes the need for a dead-man timer, which is the main reason this architecture
does not need a station module.

## 3. Release is a first-class action

A writable point's actions are exposed as oBIX ops — *"each action appears as an op"* — so **`auto` at the
reserved level is the release**, and it is reachable from the client.

Every writable entity ships with a release, and the release is as easy to reach as the write. Derive a
**held** binary sensor from the point's active level so a card never shows a setpoint as normal while Home
Assistant is holding it.

## 4. Writability is never inferred

An exported point means "oBIX may write this". It does not mean "writing this is sensible".

- An **Allow writing** flag per point, off by default, **independent of Expose**. Seeing a point and driving
  it are different decisions and get different switches.
- A **pattern backstop** refuses accumulators outright, anchored: `*Total`, `*Yesterday`, `*ThisMonth`,
  `*Consumption`. Flag or no flag. On the prior-art reference station 132 of 303 writable points were
  resettable meter totals, and writing one corrupts the energy dashboard derived from it.
- String metadata (`Name`, `UnitServes`) is never written from Home Assistant. It is writable because it is
  an ordinary property, not because anyone wants HA renaming plant.

## 5. Write, read back, confirm

Acceptance is not application. A write at a lower priority than an existing hold is accepted, returns
cleanly, and changes nothing at the output — which is the normal case here by design.

- Re-read after writing. Surface a mismatch rather than showing the optimistic value.
- **Expect "accepted but not applied" to be ordinary**, not an error: if the station is driving the point
  from above, that is the system working. Show it as *overruled by the station*, not as a failure.
- Log every write: point, old value, new value, level, who asked. A building that moves unexpectedly needs
  an audit trail.

## 6. Prove it small

- A **dry-run mode** that logs what would be written and writes nothing, so bindings can be checked against
  a live station safely.
- **One unit first.** 224 air conditioners is not where to discover the level was wrong.
- A **writability probe** per point: is it a writable type, is it exported, at what level, does the user have
  write permission, and what does the priority array currently hold. On the reference station this alone
  would have shown that nothing had been exported for writing at all.

## Entity mapping

| Point | Becomes |
|---|---|
| boolean, writable | `switch` |
| numeric, writable | `number`, with the point's own min/max and precision |
| enum, writable | `select`, from the enum range |
| an `fcu` template's slots | one `climate` — room temp, setpoint, mode, run status |

The prior-art repo already declares `climate` and `fan` features and raises a clear error on every setter,
deliberately, so HA shows the real data in native cards. When writes land those setters become real and **no
entity id or attribute name changes** — which is what makes its read half a good base to fork.
