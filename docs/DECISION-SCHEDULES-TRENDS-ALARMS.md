# Schedules, trends and alarms: what to build, and in what order

Three features were requested together: schedule import / edit / export /
migrate, trend-log history import and export, and alarm recipients in both
directions. This records what each one actually costs, which parts of
`bacpypes3` 0.1.1 do and do not support them, and the order to build them in.

Everything here was checked against the installed library's source, and the
round-trip claims were **executed** against it rather than inferred. Line
references are to `bacpypes3` 0.1.1 and will drift.

## The shape of the whole problem, in one line

**bacpypes3 0.1.1 has a complete, correct BACnet data model and a complete
APDU codec, and a deliberately thin service layer.** Every structure all three
features need is present and encodes and decodes correctly. What is missing is
almost always the glue: a client helper, a `do_*` handler, a paging loop.

That is good news for estimating — this is orchestration, not codecs — and bad
news for three things you would assume already work and do not.

## Verdicts

| | difficulty | verdict |
|---|---|---|
| Trend-log **import** | medium | **build this first** |
| Alarm **notification handlers** + GetEventInformation polling | medium-high | **build second** |
| Writing a device's `Recipient_List` | low | build, but **only after** the handlers |
| Schedule **read + migrate** | medium | build |
| Schedule **editing UI** | high | **defer indefinitely** |
| Trend-log **export** (publishing a Trend Log) | high | **do not build** |

### Why trend import first

It has the best support on both sides: a mature, well-documented ReadRange
story in the standard, a decoder in bacpypes3 that is complete and verified
correct, and a supported — if constrained — Home Assistant target with eleven
core integrations as precedent.

### Why the alarm handlers are not optional

The current state is not "no alarms". It is worse than that.

bacpypes3 has **no** `do_ConfirmedEventNotificationRequest` and **no**
`do_UnconfirmedEventNotificationRequest`, and there is no alarm-and-event
service class to mix into an `Application`. So today:

- a **Confirmed** event notification reaches no handler, raises
  `UnrecognizedService`, and **a RejectPDU goes back to the device**, which
  logs a failed recipient and may stop trying;
- an **Unconfirmed** one is **silently dropped** (`app.py:1185`).

So registering Home Assistant as an alarm recipient before writing the
handlers would make a device send alarms that we actively reject. **Feature (b)
must not ship before feature (a).**

There is a second-order effect that is actually helpful: `get_services_supported`
(`app.py:748`) is introspection-based — it sets a bit only
`if hasattr(self, "do_" + ...)`. So `Protocol_Services_Supported` correctly
advertises that we cannot execute event notification, and a careful
commissioning tool will refuse to add us as a recipient. The honest advertisement
is already right; the implementation is what is missing.

Writing the two handlers is roughly 200 lines against a complete data model.
Both are required — BTL §9.12 says a receiving device shall execute both — and
they must SimpleACK the confirmed form and parse event types they do not
recognise rather than dropping them (BTL §9.2).

### Why polling, not push, is the dependable path

**Niagara has no retransmission and no store-and-forward.** Tridium's own
documentation: unless escalation levels are defined in the AlarmClass
components in use, alarms are not regenerated, and if a BACnet device is down
when Niagara sends an alarm, the alarm is not saved for retransmission.
Niagara's default `Issue Confirmed Notifications` is **false**, so a missed UDP
notification is simply gone from the BACnet side — it survives only in
Niagara's own alarm database.

That single fact decides the architecture: **`SubscribeCOV` for live values plus
`GetEventInformation` polling for alarm state is the baseline, and pushed
notifications are an enhancement.** `AE-INFO-B` and `AE-ASUM-B` are present in
every Niagara version checked, back to AX 3.2, so polling works everywhere. If
push is used, set `Issue Confirmed Notifications` to true explicitly.

Note COV is not an alarm mechanism and never was: it carries value changes with
no event state, no priority, no acknowledgement and no
TO-OFFNORMAL/TO-FAULT/TO-NORMAL. The DS-COV BIBBs never list
`ConfirmedEventNotification`. COV is the pragmatic alternative for *values*;
polling is the pragmatic alternative for *alarms*.

### Why the schedule editing UI is deferred

Neither existing Home Assistant concept can represent a BACnet schedule.

- The **`schedule` helper** is a weekly on/off calendar: seven days of time
  blocks, each block merely *enabled*. It has no per-block value (a BACnet
  TimeValue can be a Real setpoint, an enumerated state, an unsigned, or an
  explicit NULL), no exceptions, no priority, no effective period. It covers a
  binary weekly schedule with no exceptions — the SCH-WS-I-B profile — and
  nothing else.
- A **`calendar` entity** has events with start, end and a summary. It can
  carry exception dates but has no value payload and no 1–16 priority
  arbitration, so mapping `Exception_Schedule` onto overlapping calendar events
  loses the arbitration rule entirely.

The real route is a custom Lovelace card plus a storage collection, with the
schedule held as our own JSON model. That is the single largest piece of work
in all three features **and it is not BACnet work.**

The cheap alternative that delivers most of the value: read-only schedule
display plus a few targeted write operations — "shift all setpoints by X",
"copy Monday to all weekdays", "apply this holiday" — exposed as services. No
frontend project, and the user can still change schedules from Home Assistant.

## Bench tests to run before building any of this

Three questions have no published answer anywhere, and each can invalidate a
design. Each is about thirty minutes with Wireshark against the JACE.

1. **Does a WriteProperty to a Niagara-exported `Weekly_Schedule` succeed, and
   does it persist in the station schedule?** The PICS obligation is strong —
   Niagara claims SCHED-I-B, and formal interpretation IC 135-2020-17 says a
   device whose `Exception_Schedule` is not writable cannot claim it — but no
   first-hand report of a third-party client doing this against Niagara exists,
   success or failure. **This is the highest-value test in the list.** Do it
   before committing to the schedule write path.
2. **Which Trend Log descriptor is in use — i.e. does `bySequenceNumber`
   work?** See the table below; this is a site-commissioning fact that cannot
   be worked around in code.
3. **Does a remote `Recipient_List` write survive a station restart,** and does
   it appear as a `BacnetDestination` under `AlarmService` in Workbench? BTL
   §9.8 only says persistence "should" hold, and the AX-era design derived that
   list *from* Workbench components. Test it including a reboot.

## Niagara specifics that change the design

### Writes are gated behind a station permission, not a protocol feature

The BACnet driver gives external clients **read** access to exported objects
automatically. Writes depend on an auto-created station user literally named
`BACnet` which the driver creates **with no permissions**. Until someone grants
it operator or admin write, every write fails — and it fails looking exactly
like a vendor that did not implement writability. Check this before concluding
anything is read-only.

### Two trend export mechanisms, and the wrong one costs `bySequenceNumber`

| descriptor | created by | range variants |
|---|---|---|
| `BacnetNiagaraHistoryDescriptor` | Discover + Add an existing Niagara history | byTime + byPosition only — **no bySequenceNumber** |
| `BacnetTrendLogDescriptor` | auto-created when a `BacnetTrendLogExt` is pasted onto a point | bySequenceNumber + byTime + byPosition |

Tridium describes the first as compliant only with the original "broken"
specification, superseded by Addendum B to the 2001 version. So **a site whose
histories already exist and were exported retroactively cannot use the
standard's recommended paging strategy.** Getting sequence numbers means
re-instrumenting each point with a `BacnetTrendLogExt`, which collects only
from that point forward and therefore does not help with existing history.

Two further traps: histories do **not** appear in the ordinary BACnet Export
Manager — it is the *BACnet Niagara Log Export Manager*, which is the most
common source of forum confusion — and Trend Log Multiple is client-side only
on Niagara, so an external client sees individual Trend Log objects only.

### Alarm export is narrower than it looks

Only AI/AO/AV/BI/BO/BV/MSI/MSO/MSV can alarm — exported Calendar and Schedule
components are not alarmable — with one alarm extension per point and
effectively only the out-of-range algorithm. `AE-N-E-B` is claimed in the 4.7
PICS but is **absent from both November 2025 BTL listings**, so algorithmic and
external event reporting as a server is not currently BTL-verified on Niagara.

A caveat that applies to all of the above: every current Tridium BTL page says
the product has no Certificate of Conformance, and BTL states that PICS
documents on its listings site are supplied by the manufacturer and not
independently verified. The **Listing** documents reflect real testing; the
PICS does not.

## The blocking library gaps

### `read_range` throws away everything needed to page

`service/object.py:1268` returns only the decoded value and discards
`resultFlags`, `itemCount` and `firstSequenceNumber`. So **MORE_ITEMS,
FIRST_ITEM and LAST_ITEM are invisible, and neither paging nor gap detection is
possible.** There is no paging loop at all — one request, one response.

This has to be patched or reimplemented. For gap-accurate archival there is no
way around it, and it is the same flaw that disqualifies BAC0.

Smaller things in the same method: `range_params` is a positional 5-tuple of
magic single characters (`'p'`/`'s'`/`'t'`/`'x'`) that defaults to `None` while
the body unconditionally unpacks it, so omitting it raises `TypeError`; and
`RangeByPosition`/`BySequenceNumber`/`ByTime` use a plain `Integer` for `count`
with no INTEGER16 clamp, which BTL §11.4 requires clients to apply.

The decoding, by contrast, is complete and verified: a `ReadRangeACK` carrying
two LogRecords cast out to `ListOfLogRecord` with timestamps, real values and
log status intact.

### Three verified defects in `local/schedule.py`

Relevant only if the server half reuses it, but all three were reproduced:

1. **A NULL in a TimeValue is never recognised.** `:717` (weekly) and `:668`
   (exception) test `isinstance(time_value.value, Null)`, but `value` is an
   `AnyAtomic` *wrapper* with the `Null` inside it, so the test is always
   false. Run end to end: a schedule of `21.0 @ 08:00` and `NULL @ 18:00`
   evaluated at 19:00 returns **`Null`** instead of falling back to
   `scheduleDefault`. Upstream issue #197, fixed in PR #211, **not in 0.1.1.**
2. **The local ScheduleObject refuses external targets,** raising
   `RuntimeError("restricted to referencing objects within the device")` for
   any `List_Of_Object_Property_References` entry carrying a device
   identifier (`:392-396`), and silently `continue`ing past such entries when
   the present value changes (`:475-478`). That contradicts SCHED-E-B, which
   explicitly requires external references.
3. **The LOOPR write may never have fired at all** — `arrayIndex=` passed to a
   parameter named `index`, with the `TypeError` swallowed by a bare
   `except Exception` that only logs under `_debug` (`:489-501`). Retest on
   0.1.1 before relying on the server-side schedule to command anything.

### A hardcoded Thursday in the outgoing notification path

`local/event.py:678` tests `if not destination.validDays[3]`, and index 3 of a
`DaysOfWeek` bitstring is **thursday**. So the day-of-week check is pinned to
Thursday: a `Destination` whose `validDays` excludes Thursday receives
notifications on *no* day, and one that includes it receives them on *every*
day. This silently misroutes if Home Assistant entities are published as
alarming BACnet objects.

### Only 3 of about 18 event algorithms exist

Implemented: `ChangeOfState`, `OutOfRange`, `NoneEvent`. The other fifteen
raise `NotImplementedError`, **`BufferReady` among them** (`local/event.py:1773`),
which is what a Trend Log server needs for the `T-ATR-B` buffer-ready
notification. `EventEnrollmentObject` exists but raises for any event type it
does not cover.

This mirrors Niagara's own limitation almost exactly — Niagara server-side
alarming is intrinsic only and effectively out-of-range only. Both ends give
you out-of-range and change-of-state.

### No client helpers for the alarm services

The APDUs all exist — `AcknowledgeAlarm`, `GetEventInformation` and its ACK,
`AddListElement`, `RemoveListElement`, `CreateObject`, `DeleteObject` — and
**not one has a client helper.** Each has to be constructed and sent by hand
through `self.request()`.

### No property-level COV in either direction

The client is plain `SubscribeCOV` only — whole-object, with no
`monitoredPropertyIdentifier` — and there is no `do_SubscribeCOVPropertyRequest`,
so the server cannot accept property-level subscriptions either. Niagara
supports `DS-COVP-B`, so we would be using the lesser of the two available
mechanisms.

### No serialisation helpers

`bacpypes3/json/` has no schedule or log representation at all. The JSON model
for both is ours to write.

## Round-trip risk on schedules, ranked

1. **`calendarReference` will not survive a migration. This is the landmine.**
   It is a bare object identifier with no device component, so on the target
   `calendar,1` either does not exist or is a *different* calendar — and the
   write then either fails or succeeds and is wrong. **Mitigation: resolve the
   reference on the source by reading the Calendar object's `Date_List`, and
   write it to the target as an inline `calendarEntry`,** which makes the
   schedule self-contained. bacpypes3 encodes both forms correctly, so the
   transformation is cheap. The cost is losing the shared-calendar
   abstraction — edits to the source calendar stop propagating — so **tell the
   user rather than converting silently.**
2. **`Schedule_Default` must travel with the schedule.** At Protocol_Revision
   ≥ 4 a NULL in `Schedule_Default` is the *only* relinquish mechanism, so
   copying weekly and exception schedules while omitting it silently changes
   control behaviour. Every TimeValue's type must also match it, or expect
   `DATATYPE_NOT_SUPPORTED` (47).
3. **Do not migrate `List_Of_Object_Property_References` at all.** The entries
   are target-specific instance numbers, and LOOPR is read-only on many devices
   (Niagara's PICS footnotes it as internally configured). Migrate the time and
   value content and leave the device's own wiring alone: **a migrated schedule
   that writes to the wrong points is worse than one that writes to nothing.**
4. **`Priority_For_Writing` decides who wins.** Read it, show it, and do not
   write it by default.
5. **`Exception_Schedule` resizability is optional** — IC 135-2020-25 says a
   device need not support more than *one* array element.
6. **An explicit NULL entry is load-bearing** and the HA-side representation
   must distinguish it from "no entry".
7. **Keep the 1-based Monday convention straight.** `Weekly_Schedule` indices
   1–7 are Monday–Sunday on the wire; the library maps that with
   `self.weeklySchedule[edate[3] - 1]`. Get it wrong and every schedule shifts
   by a day.

## What usually blocks a schedule write

Worth knowing before concluding a device is read-only:

- **The dominant cause of `write-access-denied` is the client also writing
  `List_Of_Object_Property_References`,** not the schedule properties.
  Confirmed three ways: YABE's maintainer diagnosed it in their own
  `ScheduleDisplay.cs`; Tridium ships a `Skip Writes` facet on
  `BacnetScheduleExport` with keys for each property precisely because some
  vendors make them read-only; Schneider MP-x/RP-C refuse LOOPR writes while
  their weekly and exception schedules are writable. **Design rule: issue every
  property as a separate WriteProperty, make each individually skippable, and
  never write LOOPR or `Priority_For_Writing` unless the device claims SCHED-E-B
  and you actually need to.**
- **APDU size, and segmentation that works in one direction only.** BTL §5.7:
  a device may claim segmentation in one direction, so it can let you *read* a
  large `Exception_Schedule` and refuse the *write*. Expect
  `abort-segmentation-not-supported`, which is an **Abort, not an Error** —
  branch on the APDU type. Capacity is small: roughly 11 weekly transitions in
  a 209-byte APDU.
- **Per-device caps separate from APDU limits**, reported as
  `no-space-to-write-property` (20), which is easy to miss.
- **Date wildcards are legitimately rejected.** `BACnetDateRange` must not
  contain special values; expect `VALUE_OUT_OF_RANGE` (37) at
  Protocol_Revision ≥ 11. Schedules written by a permissive vendor tool often
  contain them.
- **Gateway implementations diverge on read-back by design.** Carrier's i-Vu
  documents that a write followed by a verifying read may show discrepancies
  because it translates into native schedules. **Verify semantically, not
  byte-for-byte.**

## Reading `Log_Buffer`: the specified way

**`Log_Buffer` is ReadRange-only, and reading it with ReadProperty is a
specified error** — Clause 12.25.14 as amended requires
`PROPERTY / READ_ACCESS_DENIED`. This is the most common integration mistake.

The standard's own paging strategy is **find the first item with byTime, then
page with bySequenceNumber**, because a list ordered by arrival can hold
out-of-order timestamps after a backwards clock change. Two flags matter and
are easy to misread: `MOREITEMS` means "did not fit in this APDU", not "more
exist beyond your Count"; and **`FIRSTITEM` set on a resumption read means your
start point had already rolled off the buffer — records were missed.**

Three practical cautions:

- **Use positive Counts.** Negative Count is correct in the standard and in
  bacpypes3's encoder, and was **wrong in the reference implementation most
  embedded devices derive from until November 2025** — bacnet-stack #1147, an
  actual BTL certification failure, returned an incorrect `firstSequenceNumber`
  for a negative Count with MORE_ITEMS, which silently corrupts sequence-based
  paging. Also never send `byPosition` with `referenceIndex = 0`: that was an
  out-of-bounds read in bacnet-stack until September 2026.
- **`byPosition` is the only variant to count on,** and a missing variant
  returns a vague `ERROR_CLASS_SERVICES` / `ERROR_CODE_OTHER`. **Treat
  "services/other" as *fall back*, not *fatal*.** Do not trust
  `Protocol_Services_Supported` either — bacpypes3's own PR #215 documents
  `do_ReadRangeRequest` raising `NotImplementedError` while readRange was still
  advertised. Probe with a real request per device model.
- **`BACnetLogStatus` is variable length** — 2 bits at Protocol_Revision 0–6,
  3 bits at 7–19. Decode defensively.

### Timestamps have no timezone, deliberately

Addendum b to 135-2001 is titled *"Remove UTC timestamps from Trend Logs"*: the
amended text reads "the **local** date and time when the record was collected",
and `BACnetDateTime` carries no offset, no zone and no DST flag. A record is
therefore ambiguous across a fall-back DST transition and uninterpretable
without out-of-band knowledge of the device's timezone — which there is no
in-band way to learn, since `UTC_Offset` and `Daylight_Savings_Status` are
optional with no BTL requirement.

**Make the device timezone a configuration option, persist `Protocol_Revision`
per device** (a device claiming revision 0–2 may legitimately still be stamping
UTC), and accept that one hour a year is genuinely ambiguous.

## Landing trends in Home Assistant

**The only usable route is `async_add_external_statistics`.**
`async_import_statistics` requires `metadata["source"] == "recorder"`, which a
custom integration cannot claim; the only core integration calling it is the
`kitchen_sink` demo. All eleven real back-fill integrations — tibber, opower,
elvia, mill, suez_water, ista_ecotrend, srp_energy, anglian_water,
waterfurnace, solaredge — use the external form. The `statistic_id` must be
`<domain>:<object_id>` with a **colon**, not a dot.

The constraints are hard and worth knowing before designing the bucketing:

- **Top-of-the-hour alignment is enforced by a raised exception**, not rounding
  or a warning, and it raises **synchronously before anything is queued — so
  one bad row aborts the whole batch** and nothing is written. Timestamps must
  also be timezone-aware.
- **Imports land only in the hourly long-term `statistics` table.** The
  parameter that would select the 5-minute table is internal. So **trends must
  be bucketed into whole hours**, which for 1-minute or COV-driven samples is
  our work. Coarser is allowed — one row per day on the bucket's start hour —
  but never finer.
- **`mean_type` and `unit_class` are mandatory as of HA Core 2026.12.** Write
  them explicitly and ignore the legacy `has_mean` shim, which is unreachable
  once the validation raises. A temperature trend is a mean statistic
  (`mean_type=ARITHMETIC`, `has_sum=False`); a meter is a sum statistic
  (`mean_type=NONE`, `has_sum=True`, with a running sum we compute).
- **Monotonicity of `sum` is not enforced** by any validation, but the energy
  dashboard reads it and a non-monotonic series renders as negative
  consumption.
- **Re-importing the same `start` is idempotent but is a full-field replace,
  not a patch** — any column omitted is written as NULL, clobbering what was
  there. Always send complete rows. Metadata is updated on every import, so a
  unit change applies retroactively to the whole series.
- **Long-term statistics are never purged** by `recorder.purge`; removal is
  `clear_statistics`.

### Set this expectation now: the history graph cannot be back-filled

**There is no supported API for injecting historical *states*.** No
`async_import_states` exists, and the recorder's WebSocket API exposes
statistics commands only. The `ha-historical-sensor` library gave up on it —
version 3.0 removed state writing entirely. The only route is raw SQL into
`states`, which is unsupported and schema-fragile.

So imported trends appear in the statistics graph and the energy dashboard,
**not in the history view, and only at hourly resolution.** A user who wants a
1-minute discharge-air trend at 1-minute resolution in Home Assistant cannot
have it. That is an architecture limit, not something to engineer around — if
per-minute history is the real requirement, the honest answer is
Grafana/InfluxDB alongside HA, not the recorder.

## Why trend export is not worth building

- There is **no `local/trendlog.py`**. The whole ring buffer would be ours:
  `Record_Count` and `Total_Record_Count` semantics (wrap goes to **1**, purge
  goes to **0** — two different discontinuities), `Logging_Type`,
  `Align_Intervals`, `Interval_Offset`, `Stop_When_Full`, and sequence-number
  assignment.
- `BufferReadyEventAlgorithm` raises `NotImplementedError`, so the `T-ATR-B`
  buffer-ready notification that makes a Trend Log server useful to a client is
  not available.
- The data is already in HA's recorder and reachable through HA's own API.
  Re-exposing it over BACnet so a BMS can poll it is a real use case only if
  the BMS is the system of record — in which case the data probably came from
  there.

## Registering as an alarm recipient: the three routes

1. **Write `Recipient_List` with WriteProperty.** The normal answer, and for
   BTL-listed devices it is mandated: BTL §9.11 says `Recipient_List` **shall
   be writable** for any device profile that requires alarm generation. Since
   Protocol_Revision 19 this is also the formal BIBB **AE-CRL-B**, required for
   B-BC and B-AAC. **Devices below revision 19 are the risk population, not
   devices in general.** Niagara's November 2025 Supervisor PICS marks
   `Recipient_List` as always writable and the JACE-8000 BTL listing carries
   AE-CRL-B — claimed and tested *voluntarily*, since revision 16 does not
   require it, which is a good sign it is real.
2. **Notification Forwarder `Subscribed_Recipients` with
   AddListElement/RemoveListElement.** The standard's actual lifetime-based
   self-subscription mechanism, and **a trap**: it is the one that looks most
   like SubscribeCOV and is therefore most tempting, but support is optional
   for every device profile on *both* sides. Do not design around it.
3. **Do not be notified — poll `GetEventInformation`.** Devices that generate
   alarms shall be able to execute it (BTL §9.6), and it paginates via
   `moreEvents` and `lastReceivedObjectIdentifier`. `GetAlarmSummary` and
   `GetEnrollmentSummary` still exist but their execution is **deprecated**.

### What receiving notifications actually requires of us

- **We become a server for inbound requests,** bound to a stable address on
  UDP/47808 for the life of the `Recipient_List` entry. **NAT breaks this.**
  Mitigations are a BBMD with foreign-device registration — both already built,
  see [ARCHITECTURE-BACNET.md](ARCHITECTURE-BACNET.md) — or BACnet/SC, which is
  hub-based and outbound-only and which Niagara 4.14 claims as B-SCHUB. That is
  a second, independent argument for the SC work beyond encryption.
- **The device-id recipient form requires us to answer Who-Is.** It is the more
  robust form across address changes because it rebinds — but **if we never
  answer Who-Is with I-Am, it silently never delivers.**
- **`Recipient_List` persistence is a known weak spot.** BTL §9.8 says the
  contents "should" not be lost on reset and notes there is no standard
  mechanism to restore them. **Plan to re-assert the registration
  periodically.**
- APDU sizing: a device executing UnconfirmedEventNotification must accept at
  least 128 octets, since many event types will not fit in 50.

## Build order

1. Probe ReadRange with a real request per device model, and detect which
   Niagara descriptor is in use.
2. Patch or reimplement `read_range` to surface `resultFlags` and
   `firstSequenceNumber`.
3. A paging loop: byTime then bySequenceNumber, positive counts, `FIRSTITEM`
   gap detection, `BUFFER_PURGED` and `LOG_INTERRUPTED` handling.
4. Device-timezone configuration and local-to-UTC conversion.
5. Hourly bucketing with a mean-or-sum decision per point, then
   `async_add_external_statistics`.
6. `do_ConfirmedEventNotificationRequest` and
   `do_UnconfirmedEventNotificationRequest`, mixed into the Application —
   both, with the SimpleACK and tolerant parsing.
7. A `GetEventInformation` client helper for polled alarm state.
8. Read-only schedule import and an internal JSON model.
9. Schedule migration, with `calendarReference` inlined to `calendarEntry` and
   LOOPR deliberately excluded.
10. `Recipient_List` writing with periodic re-assertion, then
    `AcknowledgeAlarm` if alarms should be acknowledgeable from HA.

Steps 8–9 move earlier if bench test 1 says the write path is blocked, because
then read-and-migrate is the whole feature.

## Three premises that were wrong

Recorded because they were in the briefs that started this work, and because
each would have led somewhere wrong:

- **There is no `DS-RR-A`/`DS-RR-B` BIBB.** ReadRange support rides on the
  Trending BIBBs — `T-VMT-I-B` and `T-ATR-B` server-side, `T-V-A`, `T-AVM-A`
  and `T-ATR-A` client-side. Its execution is required for B-BC and not for
  B-AAC/B-ASC/B-SA/B-SS.
- **`AE-N-I-B` versus `AE-N-E-B` is not intrinsic versus algorithmic.** It is
  about where the monitored value lives.
- **BACnet does not restrict a Schedule to writing objects in its own device.**
  Device-locality is a property of the SCHED-I-B profile, not of the object
  type, and SCHED-E-B explicitly requires external references — though
  bacpypes3's `local/schedule.py` enforces the restrictive reading anyway.

Also: **Clause 12.24's property table contains no `W` codes at all.**
Conformance codes are only `R` and `O`, and `Weekly_Schedule` and
`Exception_Schedule` are both optional — at least one must be present.
Writability comes entirely from Annex K. So "is this schedule writable?" is
answered by the device's PICS, never by the object definition.

## A warning for anyone repeating this research

Searches on these topics surface three GitHub repositories —
`jscott3201/rusty-bacnet`, `yroussev/camber`, `jacobnash/Windrow` — with very
specific-sounding issue numbers about ReadRange and `Weekly_Schedule` write
rules. All were created in 2026, have 34, 1 and 0 stars, and have the hallmarks
of AI-generated projects. **They are not field evidence**, nothing here relies
on them, and they dominate the result pages.

Several primary sources could not be retrieved and are worth fetching by hand:
`docs.niagara-community.com` is login-gated and there is no public Niagara **4**
BACnet driver guide, so all Niagara mechanism detail here rests on the
NiagaraAX 3.x guide cross-checked against current N4 and BTL sources;
`community.se.com` returns 403, including a Schneider article on duplicate DST
trend entries whose snippets appear to conflict with the normative "local date
and time" text; `bacnetexperts.com` and `polarsoft.com` have expired TLS, and
David Fisher's scheduling, trend-log and alarm tutorials there are probably the
best secondary sources on all three topics.
