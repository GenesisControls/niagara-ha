# Putting the forked integration on the production instance

> **Superseded.** This describes the **oBIX** path. oBIX export is not
> licensed on the target station, so the transport is now BACnet — see
> [DECISION-TRANSPORT.md](DECISION-TRANSPORT.md) and
> [ARCHITECTURE-BACNET.md](ARCHITECTURE-BACNET.md). Retained because it is
> correct for a site where the `obixDriver` `export=true` feature *is*
> licensed.

> **For an instance that has never run the Niagara integration**, this
> route refuses: it upgrades an installed copy in place and the version gate
> below finds nothing to upgrade. Run the installer with `FRESH=1` instead,
> which installs the whole folder — the zip carries all 28 files.
>
> Note that the controls themselves cannot be exercised here while the add-on
> is the unmodified read-only one: `allow_write` is absent on every point, so
> no `number`, `switch` or `select` entity is created. Verifying those needs
> the new add-on against a station with one point exported for writing —
> [BENCH-RELEASE-TEST.md](BENCH-RELEASE-TEST.md).

No archive needed. You already have this integration installed, so only
**12 files** change — all of them text, none binary, and nothing is deleted.
Everything else in `/config/custom_components/niagara/` stays exactly as it is.

The point of this is **one question only**: does real Home Assistant accept
the new code? Nothing here enables writing, and nothing here goes near the
station.

## Check this first — it is a gate, not a formality

Open `/config/custom_components/niagara/manifest.json` and read the version.

- **It says `3.34.0`** → the 12 files below are exactly right. Carry on.
- **It says anything else** → stop and tell me what it says. These files are
  a delta against upstream 3.34.0. If your copy is newer, overwriting the
  eight modified files would *downgrade* them and throw away upstream fixes
  you currently have. I would need to rebase onto your version first.

## The 12 files

Four are new — nothing in your folder has these names, so there is nothing to
overwrite:

| New file | What it is |
|---|---|
| `control.py` | Shared base for an entity that writes |
| `number.py` | A writable numeric or integer point |
| `switch.py` | A writable boolean point |
| `select.py` | A writable enum point |

Eight replace a file you have:

| Replaced file | Why |
|---|---|
| `manifest.json` | Version becomes `3.34.0+write.N`, so the log says which code is running |
| `__init__.py` | Forwards the three new platforms |
| `coordinator.py` | Reads `allow_write`, the point's range, and what is held; the write and release calls |
| `climate.py` | Setters write instead of raising; setpoint bounds come from the point |
| `fan.py` | Setters write instead of raising; 0% means stop |
| `binary_sensor.py` | The *Held* sensors |
| `services.py` | The `niagara.release` service |
| `services.yaml` | Its description in the UI |

## With the Terminal & SSH add-on: use the script

`tools/install-niagara-write.sh` does the whole thing and **refuses rather
than guessing** — which is the reason it exists instead of four commands in
the right order. Upload `dist/niagara-write.1.zip` and the script to
`/config/`, then:

```
sh /config/install-niagara-write.sh
```

It reads the installed version first and stops, touching nothing, if it is
not `3.34.0`. Then it backs up to `niagara.bak` — once; a second run keeps
the original backup rather than replacing it with the already-modified copy —
unpacks, confirms the manifest now reads `3.34.0+write.*`, checks all four new
files landed, and prints the rollback command. It does not restart Home
Assistant; that stays a deliberate act.

It is tested against a fake `/config`: `tools/test-install.sh`, 70 checks,
most of them about the cases where it must *not* act. It finds the config
directory by looking for the integration in it rather than by guessing a path,
which is the mistake that cost two attempts: on a current Terminal & SSH
add-on `/config` is the **add-on's own** config directory, and Home
Assistant's is `/homeassistant`.

## By hand, file by file

If you have no shell, whichever of these you have:

**Samba share** — the easiest. Open
`\\<your-ha>\config\custom_components\niagara` in Explorer and drag the 12
files in, replacing when asked.

**File editor add-on** — for each of the four new files use the folder icon →
*New File*, type the name, paste, save. For the eight replacements open the
file, select all, paste over, save. Tedious but it works; `coordinator.py` and
`services.py` are the long ones.

**Terminal / SSH add-on** — `cd /config/custom_components/niagara` and
`cat > number.py` then paste and Ctrl-D, per file. Watch for the editor
mangling indentation if you go through a terminal that reflows.

**Studio Code Server** — drag the files into the folder in the explorer pane.

## Before you replace anything

Back up the folder. On a production instance this is the whole rollback plan,
and it is one line in the Terminal add-on:

```powershell
cp -r /config/custom_components/niagara /config/custom_components/niagara.bak
```

No terminal? Copy the folder over Samba to somewhere off the instance, or at
minimum keep copies of the eight files you are about to replace. The four new
files can simply be deleted again.

**If you installed through HACS**, HACS owns that folder: it will show the
integration as modified, and a later HACS update will overwrite these files
without asking. Fine for a test, but it means this install is not durable —
don't leave it in place and forget it. The clean fix is to point HACS at a
fork of the repository instead, which is worth doing if this verifies.

## Then

**Restart Home Assistant** — Settings → System → top right → Restart. A
config-entry reload is not enough: changed Python files are only re-imported
on a restart.

## Why this is safe on a live station

Writing needs two things to be true, and on your instance the second is false:

1. the station has an oBIX **export descriptor** for the point, and
2. the **add-on** says `allow_write` for it.

Your add-on is the unmodified read-only one. It has never heard of
`allow_write`, so every point arrives with the key absent, which the
integration reads as `False`. With that:

- no `number`, `switch` or `select` entity is created at all;
- no *Held* sensor is created;
- the `/api/write/*` routes are never called — the held-points fetch returns
  before it opens a connection, so you will not get a 404 every thirty
  seconds;
- the `climate` and `fan` setters still refuse, as they did before. The only
  thing you could notice is the wording: instead of "the bridge is read-only"
  they now name the point and say which flag to turn on.

That is not a claim, it is a test file:
`bridge/niagara-ha/tests/test_inert_on_read_only.py`, 13 tests, which feed the
coordinator the exact payload your current add-on produces and assert each
point above. If any of them ever fails, this install stops being safe and the
suite says so.

**Do not update the add-on in the same sitting.** The integration is the part
that needs a real Home Assistant to verify. The add-on is the part that talks
to the building, and it belongs on the bench JACE first
([BENCH-RELEASE-TEST.md](BENCH-RELEASE-TEST.md)).

## What to send me back

Four things, and the first two are the whole test.

**1. Any Niagara line in the log.** Settings → System → Logs → *Load full
logs*, then search `niagara`. Copy everything that matches, errors and
warnings especially. Clean looks like:

```
Loaded 1234 enabled points from add-on (5678 total, 42 device folders)
```

What I am looking for is anything containing `Traceback`, `Error setting up
entry`, `Error while setting up niagara platform`, `Platform niagara does not
generate unique IDs`, or `Unknown device class`.

A missing-file mistake shows up as `ModuleNotFoundError: No module named
'custom_components.niagara.control'` — that means `control.py` did not land,
and the other three new files are worth re-checking too.

**2. The entity count, before and after.** Settings → Devices & Services →
Niagara BMS → the *N entities* link. If that number moved, I want to know by
how much. It should not have.

**3. That the new service is registered.** Developer Tools → Actions, search
`niagara`. *Niagara BMS: Release a held point* should be there, with three
fields. You can safely run it with nothing filled in; with nothing held it
answers:

```yaml
released: 0
results: {}
reason: Nothing to release. Name a path or an entity, or pass all: true ...
```

**4. Your Home Assistant version.** Settings → About. I checked the entity
contracts against 2025.4.4 and 2026.2.3; if yours is outside that I want to
re-check against yours specifically.

## Rolling back

Delete the four new files, restore the eight from your backup, restart. Or if
you copied the whole folder:

```powershell
rm -rf /config/custom_components/niagara && mv /config/custom_components/niagara.bak /config/custom_components/niagara
```

Nothing else in `/config` was touched — no entity registry entries are
removed by this fork, no config entry is migrated, and the add-on was never
modified.

## What this still does not prove

The controls themselves. With `allow_write` false everywhere, no `number`,
`switch` or `select` entity is created, so real Home Assistant never gets to
accept or reject one. This install proves the integration **loads, forwards
its platforms and registers its service** under a real Home Assistant, and
that it leaves your read-only setup alone.

Verifying the controls needs the new add-on and one point exported for
writing, which is the bench test — not production.
