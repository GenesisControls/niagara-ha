# Niagara ↔ Home Assistant — two-way connection

Goal: drive a Tridium Niagara 4 station from Home Assistant, not just watch it.
Reading is a solved problem. **Releasing safely is the whole project.**

Status: **design stage, one experiment away from a decision.**
Run [docs/BENCH-RELEASE-TEST.md](docs/BENCH-RELEASE-TEST.md) first — it decides the architecture.

## Where it stands

Writing over oBIX is a supported path: you add export descriptors for the points you intend to be writable,
the way a Modbus server point map is built, and each descriptor carries the **priority level** the write
lands at. The client supplies a value and cannot choose the level — which is a safety feature, not a
limitation.

The open question is **release**. A write holds its level until something clears it, and nothing in the oBIX
servlet is documented as exposing Niagara's `auto` action. If the export descriptor advertises `auto` or
`override`-with-duration, a pure oBIX bridge is the answer and needs no station module. If it does not, the
station has to participate in release anyway, and a signed module becomes both less work and strictly safer.

See [docs/DECISION.md](docs/DECISION.md) for the full comparison, and
[docs/WRITE-PATH.md](docs/WRITE-PATH.md) for the rules that hold whichever transport wins.

## Prior art

[`rellis-erigon/Niagara--HA`](https://github.com/rellis-erigon/Niagara--HA) (MIT, v3.34.0) is a mature
oBIX-based **read** bridge: an HA add-on that walks the oBIX tree, holds oBIX Watches, imports trend logs,
reads the alarm console, and a thin HA custom component in front of it.

It is read-only by explicit decision, recorded in its own `PLAN-TWO-WAY.md` and dated 2026-10-07. Its
`ObixClient` has `_get`, `_post`, batch reads and Watch handling, and **no write method at all** — so adding
writes there is not a patch, it is the phase the author deliberately skipped. Its read half is still the best
starting point for a no-module bridge, and its `climate`/`fan` entities are already shaped so that setters
can become real without renaming a single entity.

## This repository

| Path | What it is |
|---|---|
| `docs/` | The decision, the write rules, the bench test |
| `GenesisHaBridge/` | Niagara station module (`com.genesiscontrols.habridge`), scaffolded — the station-side option |

The module is a standalone Niagara build, not a folder inside `jace-modules`, so a build here can never bump
`GenesisControls`' build number or overwrite its jar. It follows the same conventions: version read from
`niagara_home`, build number per target, unsigned twin for production signing, and the no-auto-install guard.

```powershell
.\gradlew :GenesisHaBridge-rt:jar
```

Needs `niagara_home` in `gradle.properties` (currently `C:\Niagara\Niagara-4.15.1.16`).
Jars land in `GenesisHaBridge/out/<version>/` — `dev-signed/`, `unsigned/`, and an empty `signed/` for the
GENESISC-signed artifact. Nothing is installed automatically.
