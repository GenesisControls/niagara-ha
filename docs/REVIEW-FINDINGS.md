# Review findings, 2026-12-08

A full review of the repository: the new BACnet datalink, the oBIX add-on and
its Home Assistant integration, the Niagara Gradle module, the documentation,
the licensing position, and a pre-publication secrets scan.

Everything here was **confirmed by reading the code path end to end or by
running it**, unless marked *plausible*. Line numbers are from the commit this
document was added in and will drift.

## What was fixed

| | |
|---|---|
| The IP-leak guard was scanning **zero files** and asserting `not []` | fixed, with 7 planted leaks proving it catches and 3 documents proving it leaves docs alone |
| A `/31` or `/32` address built cleanly and could never discover anything | refused in config |
| A hostname in `bbmd_address` raised `NotImplementedError` from inside `add_object` | refused in config, with a sentence |
| `accept_foreign_registrations` did nothing while `describe()` claimed it did | removed |
| No teardown existed: foreign re-registration timers leaked per config reload | `close_application` |
| `network_number`, malformed addresses, BDT dedup, `ws://` SC hub URIs | validated |
| **Every rescan crashed the add-on** and orphaned the station's Watch | `ObixClient.disconnect()` |
| **The template system silently vanished** on any non-UTF-8 locale | 23 `open()` calls given an explicit encoding |
| The no-auto-install guard silently did nothing when `niagara_home` came from the environment | resolved consistently; the guard now fails loudly |
| `gradle.properties` published the maintainer's Niagara install path | untracked, with an example file |
| The Gradle distribution was pinned by version but not checksum | `distributionSha256Sum` added |
| README declared oBIX as the architecture; `WRITE-PATH.md` told readers to rely on guards BACnet lacks | rewritten |
| Seven places still named the upstream author as owner, maintainer or issue tracker | repointed |
| No root `LICENSE` | MIT, with `bridge/LICENSE` retained |

The nine test failures that had been written off as "a Windows quirk, the
baseline" were **eight real bugs and one bad test**. 878 pass now, 2 skip.

## Must settle before this goes public

### 1. Git history carried local and site detail — resolved before publication

The history, not just the tree, is what a first push publishes. Two files were
already deleted from the tree but still reachable in earlier commits:

- `gradle.properties` — a `niagara_home` naming an OEM-rebranded Niagara
  install with its exact build number and on-disk layout, plus the Java 8 JRE
  patch build on the same machine. Not a credential, but the kind of detail
  that narrows a Niagara CVE to one installation. Untracking a file does not
  remove its blob.
- `docs/STUB-TEST.md` — a Windows user profile path confirming the account
  name, and an inventory of that Home Assistant instance's unrelated
  integrations and its add-on slug.

Two things that a path removal does **not** reach were found alongside them:
one commit message repeated the integration inventory, and the real site's
named areas appeared in `src/areas.py` and the area tests. So the rewrite had
three parts:

- `--invert-paths --path gradle.properties --path docs/STUB-TEST.md`,
- `--replace-text` for the rebranded install path wherever a surviving file
  quoted it — including, embarrassingly, in this document, which reproduced
  verbatim the exact string it warns about — and for the named areas, which
  were replaced consistently so the fixtures and the assertions that compare
  against them stay in agreement,
- `--replace-message`, because `--replace-text` rewrites blobs and never
  touches commit messages.

Point and device **counts** were deliberately kept: they carry the reasoning in
`areas.py` and are far less identifying than a room's name.

Published by pushing to a **freshly created** repository rather than
force-pushing. A force-push leaves the old commits fetchable by exact SHA until
GitHub garbage-collects, which a repository owner cannot trigger; recreating the
repository also discards the stale Dependabot branches, whose commits descended
from the old history, and the stored Actions logs.

**How this was verified.** Not by grepping each revision, which re-reads a blob
once per commit containing it and misses blobs no commit references any more.
Instead a single pass over every object in the store as it then stood — 265
blobs, every version of every file that had ever existed, including four
reachable from no commit — across seventeen pattern classes, plus a sweep of all
36 commit messages. (The figures are the pre-rewrite ones; the same passes were
re-run after each rewrite, and this paragraph is deliberately specific about
which repository they describe, because a stale number in the document that
certifies the audit is worse than no number.) Worth recording what that found
*clean*: not
one real IP address anywhere in the history, the RFC 5737 discipline having held
throughout; no credentials (the single `BEGIN PRIVATE KEY` hit is a deliberate
fake whose test asserts `describe()` redacts it); and only three binaries ever
committed — the Gradle wrapper and two brand PNGs — with no metadata in them.

**That verification was thorough and it was not enough.** It passed, and a
second pass then found a fire-indicator-panel point list — a real building's
life-safety layout, floor by floor — sitting in the current tree and therefore
in every commit. The gap is worth stating precisely, because it is a property of
the method rather than an oversight:

> Every one of the seventeen pattern classes asks **what shape is this** — an
> IP, a key, a path, a MAC. One further sweep asked **what is this named** — a
> room, a place, an asset. Nothing asked **is this real**, and that was the only
> question that mattered. A captured point name is byte-for-byte
> indistinguishable from an invented one. The sole marker is a human sentence
> nearby saying where it came from, and this repository had six of them.

The fix is one `grep`, and it belongs in any future audit of this repository
before the clever passes: search for the *claim*, not the data —
`verbatim`, `captured from`, `taken from a station`, `real point names`. Every
single item of the second pass sat within a few lines of one of those phrases.

Expect that grep to hit *this section*: the paragraphs below name a point, a
loading dock and a floor numbering in order to say they were removed, and the
line above lists the search terms themselves. A provenance scan matching its
own instructions is the one false positive this document guarantees. Checking
it costs a glance; assuming it costs the audit.

What the second pass removed, all of it by substitution across every blob so
that the tree and the history could not disagree:

- The fire-panel point list, in the tests **and** in `templates/fip.yaml`, which
  ships with the add-on — remediating only the tests would have left the
  disclosure in the product. Zone references replace the basement and level
  designators; the standard panel and diesel-pump nomenclature stays, because
  it describes every such panel and identifies none.
- A captured alarm record: a live alarm-database key, a real point name, and
  millisecond timestamps, which are a near-unique correlation key against any
  other record of the same site. The structure is kept — the bug it guards is
  real — and only the values changed.
- Asset tags encoding the building's floor numbering, a loading dock, and one
  switchboard's cumulative energy total.
- Two area names that the first substitution pass missed, one carrying the
  station's own misspelling.
- The provenance sentences themselves, so that a future reader is not invited
  to treat whatever is nearby as live data.

One detail deserves recording because it is the sharpest thing in the audit.
The timestamps had been deliberately sanitised to one fixed offset, and the
station's timezone to a region that has never observed daylight saving — a
careful and deliberately non-identifying choice. A single fixture was missed,
and it carried an offset an hour further ahead, on dates after daylight saving
had begun. The two cannot both be true, so the surviving offset relocated the
site to a daylight-saving jurisdiction, and the care taken everywhere else is
what made the omission legible. The literal values are left out here on
purpose: naming them would hand back the inference this paragraph exists to
record. **A partially applied sanitisation leaks more than none**,
because the inconsistency is itself the signal.

Counts were kept deliberately (they carry the reasoning in `areas.py`), on the
basis that a count is less identifying than a name. That is true item by item
and false in aggregate: once the floor numbers and area names were gone the
counts described a building on no particular continent, but while they survived
alongside, the counts worked as a *verifier* against an asset register. The
decision stands only because the names went.

### 2. The add-on shares upstream's slug and version

`bridge/niagara-ha/config.yaml` is `slug: niagara-ha`, `version: 3.34.0`, and
`manifest.json` is `3.34.0+write.2`. The whole `CHANGELOG.md` is upstream's
release history with no entry for this fork. So the published add-on presents
the same slug and version as upstream's 3.34.0 while containing substantially
different code: a Supervisor that has both cannot tell them apart, and a user
comparing versions gets a wrong answer.

Needs a product decision — a fork version scheme, and whether the slug should
change so the two can coexist. Changing the slug breaks existing installs,
which is why this was left alone.

### 3. Code scanning needs a public repository or Advanced Security

CodeQL and GitHub secret scanning are free for public repositories and
otherwise need GitHub Advanced Security, which personal accounts do not have.
`.github/workflows/codeql.yml` is committed and ready but will fail at upload
while the repository is private. `.github/workflows/checks.yml` runs `bandit`
and `pip-audit`, which need neither, so there *is* a real security check in
CI meanwhile. Dependabot alerts work on private repositories.

### 4. Two smaller ones

- `bridge/repository.yaml` and `bridge/hacs.json` sit at `bridge/`, not the
  repository root, so this will not register as a HACS repository or an
  add-on repository as laid out.
- `bridge/custom_components/niagara/brand/icon.png` is upstream's. Copyright
  is covered by MIT; **trademark is not** — a permissive licence never grants
  use of a mark. Worth a look before publishing, and replacing if it is a
  company logo rather than a generic glyph.

## Unfixed bugs in the oBIX add-on and integration

These are in `bridge/`, which is the **abandoned** transport. They were left
unfixed deliberately: the fixes are not small, the code is on its way out, and
how much of it to keep alive is a scope decision. They are recorded because
two of them are live safety-adjacent faults if anyone runs this today, and
because several describe traps the BACnet rewrite could repeat.

Ordered by consequence.

### Stale values read as healthy, indefinitely

`obix_client._parse_watch_element` returns `elem.get("status", "ok")` and never
looks at `display`. The module's own premise is that Niagara reports status
*inside* the display string and leaves the status attribute empty — the legacy
path does it correctly, the Watch path does not. Compounding it, the poll loop
refreshes every point's timestamp whether or not the point was reported, so
`age` is always ~0.

Both of the integration's staleness defences are therefore inert whenever the
Watch is active: `status in BAD_STATUSES` cannot fire because the status is
literally `"ok"`, and `age > stale_after` cannot fire because age is reset
every cycle. **A room whose BACnet proxy under the JACE stops updating reads
as a healthy number in Home Assistant indefinitely.** This is the exact fault
the project has already been bitten by once — dozens of rooms frozen at 0.0 °C.

Fix: `_status_from_display(display) or elem.get("status") or "ok"`, and only
refresh the timestamp for paths the poll actually reported.

### Any HTTP 200 that is not oBIX is read as success

All four request helpers check for an `err` element and nothing else, so any
parseable non-oBIX document passes. With an HTML login page at HTTP 200,
`write_point` returns `True` and `test_connection` returns `True` — verified.
The write is audited as having happened. This is the normal shape of a servlet
that is not enabled, which is **exactly the current situation on the target
controller**.

Fix: require the root element to be in the oBIX namespace, and have
`test_connection` additionally require `is="obix:Lobby"`.

### An applied write reported as a failure, inviting a retry

An empty 200 body makes `ET.fromstring("")` raise `ParseError`, which is in
none of the `except` tuples, so it escapes `write_point` and surfaces as
"the bridge failed while carrying this out". The write *did* land. The user
retries against a point that already moved — the thing the write queue exists
to prevent — and there is no audit record of the first write.

Fix: add `ET.ParseError` to the client's `except` tuples; treat an empty body
on a PUT as acceptance.

### The safety level is self-reported, and defaults permissive

`write_level` is read from `points.yaml` — a number a human typed in to mirror
what the Workbench export descriptor says — and nothing verifies it. Worse,
`level = policy.get("write_level") or default_level` makes the permissive case
the default: a point with no recorded level is written at an **assumed 14**.

So if an engineer wired the descriptor at level 1 and nobody recorded it, the
bridge writes to a life-safety level and the rail that exists to stop that
never fires. The client already has `read_priority_array` and
`probe_writability` and never consults them before a write.

The level rails themselves are genuinely enforced — levels 1 and 2 are refused
in code on every path, there is no bypass, and the oBIX client takes no level
argument anywhere. The weakness is in what is being checked, not whether.

**Minimum fix: refuse a write when `write_level` is unset instead of assuming
14.** This one is worth doing even to code that is being retired.

### Climate carries on commanding after a write it knows was overruled

`climate._write()` discards the result. `async_set_hvac_mode` writes the mode
and then, if the unit is off, writes power — so on an FCU whose station logic
holds mode at level 8 in HEAT, a user selecting COOL gets: mode write accepted
and overruled (correct), then **the unit started anyway, in HEAT, on a cooling
request**, with the card reporting no problem. A physical wrong outcome
produced by not reading an outcome that was computed correctly. Same shape in
`fan.async_turn_on`.

### The entities that make a hold visible are deleted every five minutes

`_purge_orphaned_entities` builds its set of valid unique IDs from the points
and the device and alarm entities, and omits the held sensors. So
`NiagaraPointHeld` and `NiagaraAnythingHeld` match "not valid" and are removed
from the registry on every point refresh — about every five minutes — and only
return on a reload. The entity the project describes as the one that keeps the
write path honest, and the station-level "is Home Assistant driving anything
in this building right now" sensor, both vanish shortly after startup, taking
any card or automation with them. The log line even calls them points that no
longer exist.

### A dropped write is reported as success

`_async_post_write` branches on `409`, `504`, `"failed"` and `"not_in_effect"`
and lets everything else fall through to a debug log. The write queue drops a
request older than 60 seconds and completes it with `outcome: "expired"`,
which the API returns as **HTTP 200**. So a user drags a setpoint, the add-on
was mid-rediscovery for over a minute, the write was never sent, and Home
Assistant says nothing. There is no audit entry either.

Fix: invert to an allow-list — only `applied`, `not_in_effect`, `released`,
`dry_run`, `probed` are non-errors — and give `expired` its own message.

### The rest, in brief

- **`test_connection` raises instead of returning False.** It catches only
  `requests.RequestException`, so the `ObixError` it raises itself — the normal
  Niagara shape for a permissions problem on the oBIX user, and the most
  likely first-run failure — escapes into a bare `main()`. The process dies
  and s6 restarts it in a hot loop instead of backing off.
- **A 504 does not cancel the write.** The API gives up at 8 seconds; the
  queue keeps the request for 60. Between the two, Home Assistant has been
  told the write failed and the write can still fire.
- **`allow_write` changes need a reload**, contrary to the stated reason for
  forwarding all platforms unconditionally. The platforms iterate points once
  at setup, and `climate`/`fan` read `allow_write` off a `NiagaraPoint`
  captured at construction which later refreshes replace. So the user turns on
  Allow writing and the thermostat keeps telling them to turn on Allow writing.
- **`unique_id` is not unique across config entries.** `NiagaraEntity` keys on
  the point path alone with no host, while the device and station entities
  correctly include it. Two JACEs of the same build sharing a point path means
  the second entity is rejected at registration. Note the fix is not free: it
  orphans every existing entity, so it needs an `async_migrate_entry` — and
  the BACnet move needs one anyway, so do both migrations at once.
  Multi-station is broken elsewhere too: `niagara.release` and
  `niagara.generate_card` both do `next(iter(entries.values()))` and act on an
  arbitrary station.
- **The fan speed slider writes to the drive's feedback point.** There is no
  separate command slot, so `SET_SPEED` writes to the status point it reads
  the actual speed from. Best case the write is refused; worst case somebody
  allowed that point and the dashboard reports the speed HA asked for as the
  speed the fan is doing.
- **The enum range and the engineered range are unenforced on the write path.**
  `_PointView` hard-codes `enum_range = []` although `points.yaml` stores it,
  and nothing checks `minimum`/`maximum` although discovery collects them. A
  direct API write of 1000000 to a 4–12 °C setpoint passes every rail; the
  number entity's clamp is the only guard and both climate and the REST API
  bypass it.
- **The coordinator builds its own `aiohttp` session** instead of using HA's
  shared one, so a slow add-on leaks a session per retry of
  `ConfigEntryNotReady`, and `_get_session` resurrects one after shutdown.
  `async_shutdown` also never calls `super().async_shutdown()`.
- **A stale held file can forget every hold.** A torn `load_held()` yields
  `{}`, which is then written back with only the new entry.
- **`_async_fetch_held` keeps its last value on any failure**, at debug level,
  so a released hold can show as held forever and vice versa.
- **The connection-loss backstop in the Watch path is dead code**
  (`if changes is None` — the function returns `{}` on every failure, never
  `None`).
- **`scan_interval` has no range.** `0` gives a refresh loop with no gap and
  `stale_after = 0`, so every entity goes unavailable and the add-on is
  hammered, with nothing to explain it. The options flow already uses
  `vol.Range` for a sibling setting; the user step does not.
- **Dead code:** `_watch_poll_refresh`, `batch_read` (~46 lines),
  `_has_batch_service` (set and logged, never read for a decision).
- **Late imports inside coroutines** in the coordinator and `auto_repair`,
  which HA flags as blocking imports in the event loop.

### Test quality

The write-rails suite is genuinely good — it tests decisions rather than
mechanics and enforces the no-level invariant on the signatures themselves.
The gaps are specific:

- `test_watch_parsing`'s fixture sets `status="ok"` **and** a matching
  `display`, so it cannot tell whether `display` is parsed, and it asserts the
  defaulted `"ok"` as desired behaviour — which is the stale-values bug above.
  A fixture with `display="0.00 °C {stale}"` and no status attribute would
  have caught it.
- The write-path `FakeResponse` has no `status_code` and a `raise_for_status`
  that always returns None, and no test uses an empty or non-oBIX body. That
  is why the two HTTP-200 bugs above are untested across thirty-odd tests.
- `test_ha_controls`'s fake coordinator returns `{"outcome": ...}` directly,
  so the tests never touch `_async_post_write` — which is where the dropped-
  write bug lives.

**The single most important missing test** is a parameterised check of
`_async_post_write`'s outcome mapping: `(200, "applied")` and
`(200, "not_in_effect")` no error; `(200, "expired")`, `(200, "failed")`,
`(409, "refused")`, `(504, ...)`, `(500, {})` all raising. It is the one
function that decides whether a write the building never took is shown to a
person or swallowed, and it needs no Home Assistant runtime.

Tests that drove the real coordinator over HTTP against a stub add-on existed
and were deleted earlier in this project. They covered five of the bugs above.
Losing them was expensive.

## What CodeQL found

CodeQL `security-extended` ran on the first push, over Python and the Actions
workflows. The Actions analysis is clean. Python reported **25
error-severity** findings and no warnings, every one of them in
`bridge/niagara-ha/src` — the oBIX add-on. Nothing in `bacnet/` and nothing in
`bridge/custom_components/`.

Two notes on how this is wired, because the arrangement is unusual:

- Code scanning needs a public repository or Advanced Security, so the upload
  fails here. The **analysis itself completed** — so
  `.github/workflows/codeql.yml` keeps the SARIF as an artifact and
  `.github/scripts/report_codeql.py` reads it, writes a table to the job
  summary, and fails the job. That is a working check on a private
  repository, not a red X meaning "not entitled".
- The 25 below are recorded in `.github/scripts/codeql-baseline.txt`, so they
  are reported on every run and do not fail the build, while anything **new**
  does. A gate that fails on 25 pre-existing findings in a component being
  retired is a gate somebody switches off. The baseline keys on rule and file
  with no line number, which has a real cost: a second finding of the same
  rule in the same file will not fail the build. A test asserts that nothing
  outside `bridge/niagara-ha/src/` can be baselined at all.

### Fixed: the station's Watch href was accepted verbatim (`py/partial-ssrf`)

The one exploitable finding in the set, and worth the whole exercise.

A Watch is created by POSTing to `/watchService/make/`, and the station
answers with the new Watch's href. `_create_watch` took an absolute href
**as-is**, and every later Watch request — add, pollChanges, pollRefresh,
remove, delete — is a POST to it. `requests` applies a session's `auth` to
whatever host it is handed, so an href on another host would have sent the
oBIX user's password there.

It needs a compromised station or a MITM, and a MITM is realistic because
this client is routinely configured with TLS verification off. `_origin` now
refuses a Watch that is not on the configured station, normalising scheme
case and default ports so a legitimate href is never refused — a guard that
fires on a good response gets deleted by the next person debugging a Watch.
Refusing costs nothing: the caller already falls back to reading points
directly. Nineteen tests in `tests/test_obix_origin.py`.

The two `py/partial-ssrf` entries still in the baseline are `_get` and
`_post`, where a path is appended to a fixed base URL. Only the path is
influenced and concatenation cannot override the scheme or host, so no
request can leave the station; traversal inside the station's own URL space
is of no consequence, because the credentials are the station's own.

### False positive: `py/path-injection` ×3

Checked rather than assumed. All three build a path from a template id, and
all three are downstream of

```python
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
```

which is anchored at both ends and admits no `/`, `.` or `\`. CodeQL does not
model a regex as a sanitiser. Baselined rather than suppressed in the source,
so that loosening the regex makes it visible again.

One real inconsistency found while checking, too small to fix separately:
`validate_template_payload` strips its input before matching, and
`delete_user_template` does not. Python's `$` also matches before a trailing
newline, so `"abc\n"` passes the regex there. It cannot traverse — it just
fails to find a file — but `\Z` would be exact.

### Not fixed: `py/stack-trace-exposure` ×7

Flask handlers in `web.py` put exception detail into the HTTP response. Real,
and the class here most worth fixing. Mitigated by the add-on being
ingress-only — `config.yaml` declares no `ports:` mapping, so the UI is
reachable only through Home Assistant's authenticated ingress proxy, and the
audience for a leaked traceback is a signed-in HA user. Seven handlers in
2,600 lines of retired UI, so it was not done tonight.

### Not fixed: `py/log-injection` ×13

A value from a request or from the station reaches a log line without having
its newlines stripped, so a crafted point name can forge log entries. The
lowest-consequence class here: the log is a text file an engineer reads, it
gates no decision and nothing parses it.

The right fix is one `logging.Filter` installed once, not edits at thirteen
call sites — and worth knowing before starting: **CodeQL will not recognise a
filter as a sanitiser**, so these entries stay in the baseline afterwards and
have to be removed by hand once the filter is in.

## The Niagara module

`GenesisHaBridge` contains one source file, a 46-line frozen enum. There is no
`BModule`, no component, no lifecycle, no thread and no code that writes a
point — so nothing can destabilise a station and nothing can get the priority
array wrong, because nothing runs. What is there is correct and conventional.
The README's "scaffolded and building" overstates it, and now says so.

Two things to fix:

- **`module-permissions.xml` requests `NETWORK_COMMUNICATION` to `hosts="*"`
  on the MQTT ports**, and justifies the wildcard with controls stated as
  present: "MqttWire refuses any port other than the two below, and the
  service refuses a broker host that is empty or unresolvable." There is no
  `MqttWire` and no service — the module is one enum. So the jar asks a
  station for outbound access to any host while its stated mitigation does
  not exist, and under the new direction the transport is BACnet anyway, so
  these are the wrong grants entirely. Delete them until the code that needs
  them exists. The enum's own doc comments inherit the same stale contract.
- **`build-4.15.number` is a tracked build counter** that every build
  rewrites, so it dirties the tree on each build and will conflict on every
  merge. The comment argues the trade-off well — a missed bump means two
  different jars sharing one version — so this is a judgement call, not an
  obvious removal. It should be deliberate rather than accidental.

Also: `build.gradle.kts`, `settings.gradle.kts` and
`genesisHaBridge-rt.gradle.kts` all carry "Copyright 2026 GenesisControls.
**All Rights Reserved.**", which sits oddly against an MIT root licence. Drop
that clause if MIT is the intent.

*Plausible, needs one check:* `module-permissions.xml` is copied into
`META-INF/`, but its own comment says the build copies it into
`META-INF/module.xml` and that the root element must therefore be
`<permissions>`. Those cannot both be true. The failure mode the comment warns
about — the station silently refusing every connect with a
`SocketPermission` denial — is severe enough to confirm by unzipping one built
jar rather than inheriting from a comment.

## The server half: write it, do not adopt either candidate

Both candidate projects were read at source.

**Neither implements a priority array**, and both made the same choice at the
same line: they instantiate bacpypes3's **non-commandable** object classes
(`AnalogValueObject`, not `AnalogValueObjectCmd`). Those classes do not have
`priorityArray`, `relinquishDefault` or `currentCommandPriority` at all — the
properties are not unimplemented, they do not exist on the object. Everything
follows from that: no array to write into, so no priority to honour, so no
level to configure, so no slot for Null to clear. bacpypes3 then logs
`"priority is ignored"` and the value clobbers `presentValue` unconditionally,
at priority 1 or 14 alike. In this installation that makes the station's
level-8 logic, the BMS and Home Assistant last-writer-wins.

The write priority each project *does* implement is on its **client** half —
writes out to other controllers — which is the half not needed here.

- **`magliaral/ha-bacnet-hub`** — MIT, forkable. 569 commits, last
  2026-09-26, so quiet for ~2.5 months. Pinned to `bacpypes3==0.0.108`, three
  releases behind. Its Home Assistant scaffolding is the more mature of the
  two. It also carries a two-step COV trigger hack that becomes harmful once
  the array drives recalculation, and ~4,900 lines of client code not needed
  here. No `select` → multi-state mapping; fan is on/off only.
- **`BlackCreekInd/ha-bacnet-bridge`** — **no LICENSE file and no licence
  grant.** Default copyright, all rights reserved: it cannot be forked,
  modified or shipped, whatever its merits. Everything else about it is
  promising — a tidy 222-line server module, instance numbers persisted via
  HA's `Store`, and tests that run real UDP on loopback — so the cheapest
  possible action is to open an issue asking the owner to license it MIT or
  Apache-2.0. It is two weeks old and a single-author burst, so that may well
  succeed.

Nothing else in the ecosystem fits: the closest alternative is Node.js, one is
GPL-3.0, one has no code behind its README, and `AnalogValueObjectCmd` returns
zero results across every `custom_components` path on GitHub. **Nobody in the
Home Assistant ecosystem has a real server-side BACnet priority array.**

### Why writing it is cheaper than it sounds

bacpypes3 already ships the server role, tested: Who-Is/I-Am, Who-Has/I-Have,
ReadProperty, ReadPropertyMultiple, WriteProperty, ReadRange, the device
object with a served object list, the COV server with subscription lifetimes
and both notification kinds — and **a real 16-level priority array** in
`local/cmd.py`, including all-Null initialisation, write-into-slot,
`recalculating()` falling back to `Relinquish_Default`,
`currentCommandPriority` maintenance, `priorityArray` correctly read-only to
clients, and **relinquish by Null**. There are working samples:
`mini-device-revisited.py` is a minimal server with commandable points via the
priority array, and `cov-server.py` a COV server.

What has to be built: the object factory using the `Cmd` variants; the
priority policy (default 14 or 15 where the APDU names none, instead of the
standard 16; `writeAccessDenied` for 1 and 2); the decision about where Home
Assistant's own state lives in the array; the BACnet→HA monitor with an echo
guard and a defined meaning for a relinquish; `select` → multi-state and fan
percentage mapping; and a config-flow option for the level.

**Recommended order**, and the third item is a design decision to make before
writing code:

1. Swap to `AnalogValueObjectCmd`, `BinaryValueObjectCmd` and a local
   `class MultiStateValueObjectCmd(Commandable, MultiStateValueObject)`
   (bacpypes3 ships `Commandable` only on `MultiStateOutputObject`). One
   change, and the array, relinquish default and Null handling all arrive
   library-tested.
2. Subclass `Commandable.write_property` for the policy. Roughly thirty lines,
   and it is the core of the requirement.
3. **Decide where Home Assistant's state sits in the array.** Assigning
   `presentValue` directly — which is what both candidates do — silently lands
   at slot 16, *below* the relinquish default. Get this wrong and every
   slider move becomes a permanent hold.

One migration hazard to fix before porting rather than after:
`coordinator.async_write` defaults to `action="override"`, which under BACnet
would silently become a permanent hold at priority 14 on every slider move.

## Licensing

The position is **compliant**, and the problems were attribution rather than
licence violation.

`bridge/LICENSE` is MIT, `Copyright (c) 2026 rellis-erigon`. MIT requires the
notice to travel with all copies and substantial portions, so that file must
stay exactly where it is, with that line intact — not edited to name the new
owner and not replaced by the root licence. MIT requires no NOTICE file and no
change statement; `bridge/UPSTREAM.md` provides a change record voluntarily,
which is good practice and worth keeping.

The root is now MIT, which is the only choice needing no renegotiation: a
permissive root covers the mixed tree uniformly and MIT's sole obligation is
satisfied by leaving `bridge/LICENSE` in place.

**`bacpypes3`'s own metadata is self-contradictory** and this is worth an
upstream issue. In the installed `bacpypes3-0.1.1.dist-info/METADATA`, line 8
is `License-Expression: MIT` and line 11 is
`Classifier: License :: OSI Approved :: BSD License`. Those cannot both be
right, and **no licence text ships at all** — no `LICENSE` in the dist-info,
nothing in the package, and GitHub detects no licence on the repository. Both
candidates are permissive and MIT-compatible, so this imposes nothing on this
repository today. The obligation arises only if `bacnet/` is ever shipped with
bacpypes3 bundled — a container image, a wheel with vendored dependencies, an
add-on that embeds it — at which point a copy of the actual text must travel
with it, and the MIT-versus-BSD question has to be resolved first.
`bacnet/requirements.txt` pins `0.1.1` so the question is at least about a
known version.

One correction to `DECISION-TRANSPORT.md`, which said PyPI "reports none": the
installed metadata *does* declare MIT via `License-Expression`. What is
genuinely absent is the licence **text**, not the declaration.

### No proprietary software is redistributed

`git ls-files | grep -i jar` returns exactly one file, the standard Gradle
7.6.4 wrapper. No Tridium jar is tracked. The build resolves them from the
local install through the Tridium plugins, there is no vendored-jar directory,
and the module's only Niagara-derived content is API *names*, which is
unavoidable and not redistribution. The build also actively deletes the jar
the Niagara plugin auto-installs — and that guard, which was silently doing
nothing in the recommended configuration, now works.

### The git history attributes upstream's code to this project's owner

All commits are authored by this project's owner, including the one that
imported upstream's ~90 files, so `git blame` and GitHub's contributor graph
credit upstream's read bridge entirely to this project. MIT does not require
preserving history, so this is not a violation — but it is the largest
remaining misattribution and publication makes it permanent. Either leave it
and rely on `bridge/UPSTREAM.md`, which is acceptable and is what the audit
called the lowest-effort honest option, or re-import with upstream's history
as a real fork or subtree merge so blame resolves correctly. Worth a decision
rather than a default, and it is the same decision as §1 above since both are
history rewrites.

## Secrets scan: clean

No credentials of any kind in the tree or the history — no tokens, keys, JWTs,
PEM bodies or credentials in URLs. Every credential path is injected from the
environment or prompted for, never literal.

Every IPv4 address in the repository is RFC 5737 documentation space,
`127.0.0.1` or `0.0.0.0`. **Zero** hits in `10.x`, `172.16-31.x` or
`192.168.x`, and none routable. No FQDNs beyond third-party references, no
real station or point paths, no MAC addresses, no licence keys, no station
backups. No email addresses in any tracked file — the owner's appears only in
commit metadata, as expected — and none belonging to anybody else.

One judgement call was made here and later reversed. A misspelled cabinet
name was flagged rather than changed, on the reasoning that it carried no
customer, building or address. That was true in isolation and wrong as a
join: a unique misspelling is a better search key than a correct name,
because it matches an asset register or a tender document almost uniquely.

## Still outstanding

The evaluation of **schedules, trend histories and alarm recipients** has since
reported, and its verdicts and build order are in
[DECISION-SCHEDULES-TRENDS-ALARMS.md](DECISION-SCHEDULES-TRENDS-ALARMS.md).
Two things in it belong here as well, because they are defects rather than
design:

- **Registering Home Assistant as an alarm recipient today would be worse than
  not doing it.** bacpypes3 implements neither event-notification handler, so a
  confirmed notification raises `UnrecognizedService` and **returns a RejectPDU
  to the device**, which logs a failed recipient and may stop trying; an
  unconfirmed one is dropped in silence. The handlers have to come first.
- **`read_range` discards `resultFlags`, `itemCount` and
  `firstSequenceNumber`** (`service/object.py:1268`), so paging and
  missed-record detection are impossible without patching or reimplementing
  it. The decoder is complete and correct; it is the one blocking gap in trend
  import.

Three defects in `local/schedule.py` and a hardcoded Thursday in
`local/event.py:678` are recorded there too. They matter only if the server
half reuses those modules, which is a decision not yet made.

A separate strand of that research — Annex K BIBB detail, schedule
writability, and real-world ReadRange support — was still running when this
was written. Anything it adds goes into that document, not this one.
