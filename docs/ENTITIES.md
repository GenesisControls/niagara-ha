# The Home Assistant side

What a writable point becomes, and the three decisions behind it.

## Which points become controls

A point gets a control entity only when **`allow_write` is on**. `writable`
says the station would accept a write; `allow_write` says this bridge will
send one. They are different questions, and a dashboard offering a knob
nobody enabled is worse than one offering no knob at all.

| Point type | Entity | Notes |
|---|---|---|
| `numeric`, `integer` | `number` | Bounds from the point's own facets |
| `boolean` | `switch` | Unreadable value reads as *unknown*, never as off |
| `enum` | `select` | Options are the station's own tags, verbatim |
| `string` | — | `writer.encode` refuses the type outright |

A published FCU or fan keeps its `climate` and `fan` entity and those setters
now write, slot by slot, for whichever slots were allowed. A unit whose
setpoint is allowed but whose mode is not can have its temperature changed
and not its mode, which is usually exactly right.

The platforms are forwarded whether or not anything is writable today.
Otherwise allowing a point in the add-on would do nothing in Home Assistant
until somebody reloaded the integration by hand — indistinguishable from the
write path being broken.

## Three decisions worth knowing about

**A setpoint's bounds come from the station.** Home Assistant's own default
for a number is 0–100. That is wrong for every temperature setpoint in a
building and inviting for a chilled water setpoint that tops out at 12, so
the `min` and `max` facets are read off the point, stored in `points.yaml`
and handed to the integration. A point that reports no range gets a **typed
box rather than a slider** — a slider track is a claim about the span, and
there is none to make. The box bounds are wide and exist only to stop a typo.

**A write the station overrode is not a failure, and is not shown as one.**
Home Assistant writes *below* the station's own logic, so when the station is
driving a point the station wins and the output does not move. The add-on
reports that as `not_in_effect`. The entity logs it, does not raise, and —
the part that matters — does not show the value that was written, because the
building never reached it.

**A held point does not look like an ordinary one.** Every control carries
`niagara_held`, and each writable point gets a *Held* binary sensor, with one
`Points held from Home Assistant` sensor for the station. This is half the
answer to the hazard upstream refused two-way control over: a point held from
Home Assistant otherwise reads identically to one the station is running, so
nobody can tell why a schedule stopped mattering. The other half is the
priority level — below the station's own logic, a forgotten hold cannot stop
the building.

## Giving a point back

```yaml
action: niagara.release
data:
  entity_id: number.fcu1_setpoint
```

```yaml
# The panic button: everything the bridge is holding, back to the station.
action: niagara.release
data:
  all: true
```

Release is always in the safe direction, so there is no dry run and no
confirmation — a panic button that argues is no use. It is also **never gated
on `allow_write`**: if a point is held, giving it back must not depend on a
flag somebody may since have turned off. One point that will not release does
not stop the rest.

## Testing

The entity logic is tested in `bridge/niagara-ha/tests/test_ha_controls.py`,
against a stubbed Home Assistant (`tests/hastub.py`). Home Assistant itself
needs Python 3.13 and this environment is 3.12, so
`pytest-homeassistant-custom-component` cannot be installed; pinning an old
Home Assistant instead would test against an API the integration does not
target.

So what is tested is **ours**: the bounds a setpoint offers, whether a boolean
reads as off or as unknown, which station tag an HVAC mode writes, whether a
written value is shown after the station said it did not take effect. What is
**not** tested, and still needs a real Home Assistant, is the contract: that
the base classes are subclassed the way HA expects, that the platforms are
discovered, that each device class is one HA accepts for that domain. A stub
cannot answer those — it would only restate the assumption.
