# Niagara ↔ Home Assistant — two-way connection

Drive a Tridium Niagara 4 station from Home Assistant, not just watch it.

**Architecture decided: stock `obixDriver` export table, no custom Niagara module.**
See [docs/DECISION.md](docs/DECISION.md).

## How it works

Niagara's own oBIX driver already does the hard part. On the `ObixNetwork`'s `Exports` folder, the **Obix
Export Manager** has a **Discover** button that enumerates every writable point in the station; you add an
export descriptor per point and choose the **priority level** it writes at. That reserves the input for oBIX
clients — Niagara creates a link nub so Framework logic cannot contend for it, and faults the export if the
level is already linked.

The safety story is one drop-down: **give Home Assistant a level below the station's own logic** (station at
8, HA at 14–15). Then the station always wins, and a hold Home Assistant forgot to release cannot break the
building. Release is the point's `auto` action, which oBIX exposes as an op; better still, `override` carries
a `duration` that Niagara expires by itself, so a hold survives Home Assistant being restarted.

That is the whole reason this needs no station module and no second protocol.

**One caveat worth checking per site:** the oBIX *server* needs the `obixDriver` licence feature with
`export=true` plus the `web` feature. The client half comes free; the server half does not.

## Plan

| Step | Where |
|---|---|
| 1. Confirm licence and request shapes on a bench JACE | [docs/BENCH-RELEASE-TEST.md](docs/BENCH-RELEASE-TEST.md) — **not done** |
| 2. Fork the read bridge and add the write path | `bridge/` — **done** |
| 3. Rules every write obeys | [docs/WRITE-PATH.md](docs/WRITE-PATH.md) |
| 4. The write API | [docs/API.md](docs/API.md) |
| 5. Write-capable Home Assistant entities | [docs/ENTITIES.md](docs/ENTITIES.md) — **done** |
| 6. Check the entity contract against a real Home Assistant | [docs/STUB-TEST.md](docs/STUB-TEST.md) — install fresh, point it at a stub, **awaiting the log** |
| 6b. The same against an instance that already runs the read-only bridge | [docs/INSTALL-PRODUCTION.md](docs/INSTALL-PRODUCTION.md) — 12-file delta; cannot exercise the controls |

830 tests pass. Nine fail, and did before this fork touched anything — they
are Windows-specific and recorded as the baseline in
[bridge/UPSTREAM.md](bridge/UPSTREAM.md). The installer has its own suite,
`sh tools/test-install.sh tools/install-niagara-write.sh dist/niagara-write.1.zip`,
70 checks, most about the cases where it must refuse.

## Prior art — the thing to fork

[`rellis-erigon/Niagara--HA`](https://github.com/rellis-erigon/Niagara--HA) (MIT, v3.34.0) is a mature
oBIX **read** bridge: an HA add-on that walks the oBIX tree, holds oBIX Watches, imports trend logs into
long-term statistics, reads the alarm console, and a thin HA custom component in front of it.

It is read-only by explicit decision (`PLAN-TWO-WAY.md`, 2026-10-07) — and its reasoning was sound for the
architecture it assumed: a hold *above* the station's logic. At level 14 the hazard does not arise, which is
what reopens the question.

Its `ObixClient` has `_get`, `_post`, batch reads and Watch handling and **no write method at all**, so this
is new code rather than a patch. Its `climate` and `fan` entities already declare their features and raise a
clear error on every setter, deliberately, so **when writes land no entity id or attribute name changes.**

## This repository

| Path | What it is |
|---|---|
| `docs/` | The decision, the write rules, the API, the bench confirmation |
| `bridge/` | Fork of the upstream read bridge, with the write path added |
| `GenesisHaBridge/` | A Niagara station module, scaffolded and building — **parked** |

`GenesisHaBridge` was the station-side option, needed only for a station-side dead-man release. That is no
longer required (`override`-with-duration expires itself, and a level below station logic cannot hurt
anything), so it is kept rather than developed — useful if a site lacks the oBIX export licence, or if
query-based discovery and push-instead-of-poll ever justify a signed module on their own.

It is a standalone Niagara build, deliberately not a folder inside `jace-modules`, so a build here can never
bump `GenesisControls`' build number or overwrite its jar. Same conventions: version read from
`niagara_home`, build number per target, unsigned twin for production signing, no-auto-install guard.

```powershell
.\gradlew :GenesisHaBridge-rt:jar
```

Jars land in `GenesisHaBridge/out/<version>/` — `dev-signed/`, `unsigned/`, and an empty `signed/` for the
GENESISC-signed artifact. Nothing is installed automatically.
