# The write API

> **Superseded.** This describes the **oBIX** path. oBIX export is not
> licensed on the target station, so the transport is now BACnet — see
> [DECISION-TRANSPORT.md](DECISION-TRANSPORT.md) and
> [ARCHITECTURE-BACNET.md](ARCHITECTURE-BACNET.md). Retained because it is
> correct for a site where the `obixDriver` `export=true` feature *is*
> licensed.

> Not all of it is moot. The **HTTP surface** and the `outcome` taxonomy
> (applied / overruled / refused / failed) are transport-independent and
> carry over to BACnet unchanged — that taxonomy is the abstraction boundary
> that made the Home Assistant side transport-agnostic. What does **not**
> carry over: the `override`-with-`duration` default, because BACnet has no
> timed override, and the claim that `write_level` is "recorded here, not
> chosen here", because there is no export descriptor to choose it — under
> BACnet the client does. See [WRITE-PATH.md](WRITE-PATH.md) §0.

Added by this fork to the add-on's existing read-only API. Nothing here
touches the station directly: the poll loop owns the oBIX connection, so a
request crosses `write_queue` on disk and the loop answers it. One writer per
station, one audit log, one opinion about what is held — and the loop already
knows each point's value, which is what makes read-back honest.

Latency is at most a second: the loop drains the queue on every idle tick
rather than once per poll interval.

## Before anything: probe

```
GET /api/write/probe?path=/config/AHU1/Setpoint
```

Call this first on a new site. "Nothing is writable" otherwise looks identical
whether nothing has been exported for writing, the oBIX user lacks write
permission on the category, or the points are genuinely read-only types. The
`message` says which.

It also reports `can_release` and `can_override` — whether the point
advertises `auto` and `override` as oBIX ops. **If `can_release` is false,
that point must not be held from Home Assistant**, because nothing could give
it back.

## Allowing a write

```
GET  /api/write/policy?path=...
POST /api/write/policy   {"path": ..., "allow_write": true, "write_level": 14}
GET  /api/write/allowed
```

`allow_write` is off by default and **independent of `enabled`**. Exposing a
point says "I want to see this"; writing it is a different decision.

`write_level` is **recorded here, not chosen here.** The level is engineered on
the oBIX export descriptor in Workbench. This is where the bridge is told what
that descriptor says, so it can refuse a point whose level turns out to be 1 or
2. Keep it below the station's own logic — see
[WRITE-PATH.md](WRITE-PATH.md).

`/api/write/allowed` answers "what can Home Assistant move right now", which
is the question to ask before a commissioning visit.

## Writing

```
POST /api/write   {"path": ..., "value": 21.5}
POST /api/write   {"path": ..., "value": 21.5, "action": "write"}
POST /api/write   {"path": ..., "value": 21.5, "duration": "PT15M"}
POST /api/write   {"path": ..., "value": 21.5, "dry_run": true}
POST /api/write/release   {"path": ...}
```

**The default action is `override`, not `write`**, and that is the important
default: an override carries a duration Niagara expires by itself, so a hold
survives Home Assistant being restarted or upgraded without anything here
having to remember. `"action": "write"` gives a hold that persists until
released — use it only for a value that should.

`dry_run` logs what would be sent and sends nothing. Use it to check bindings
against a live station safely.

Release is never gated on `allow_write`: if a point is held, giving it back
must not depend on a flag somebody may since have turned off.

## Reading the outcome

| `outcome` | HTTP | What it means |
|---|---|---|
| `applied` | 200 | The value reached the output. |
| `not_in_effect` | 200 | **Accepted, and correctly did nothing** — the station is driving the point from a higher level. This is the ordinary case by design and is not a failure. Do not retry it. |
| `released` | 200 | `auto` invoked; the level is given back. |
| `dry_run` | 200 | Nothing was sent. |
| `unknown` | 200 | Written, but the point could not be re-read to confirm. |
| `refused` | 409 | A rail said no, before anything left the bridge. The `message` says which. |
| `failed` | 200 | The station did not accept it. |
| `unknown` | 504 | **The bridge did not answer in time.** This does NOT mean the write failed — the loop may be reconnecting. Check the point and the audit log before retrying. |

The 409-versus-504 distinction is the one to code against: a refusal is a
decision and will be the same next time; a timeout means nobody knows.

## After the fact

```
GET /api/write/held
GET /api/write/audit?limit=100
```

`held` is what the bridge currently holds and at which level, so a card never
shows a setpoint as normal while Home Assistant is holding it.

`audit` is every write, newest first — **including the refused ones**. A
building that moves unexpectedly needs to be able to answer "did we do that",
and so does a building that didn't move when someone expected it to.
