# Putting the forked integration on the production instance

The point of this is **one question only**: does real Home Assistant accept
the new code? Nothing here enables writing, and nothing here goes near the
station.

Package: `dist/niagara-integration-write.1.zip` — the `custom_components/niagara`
folder, 28 files, nothing else.

## Why this is safe on a live station

Writing needs two things to be true, and on your instance today the second is
false:

1. the station has an oBIX **export descriptor** for the point, and
2. the **add-on** says `allow_write` for it.

The add-on on your instance is the unmodified read-only one. It has never
heard of `allow_write`, so every point arrives with it absent, which the
integration reads as `False`. With that:

- no `number`, `switch` or `select` entity is created at all;
- no *Held* sensor is created;
- the `/api/write/*` routes are never called — the held-points fetch returns
  before it opens a connection, so you will not get a 404 every thirty
  seconds;
- the `climate` and `fan` setters still refuse, as they did before. The only
  change you could notice is the wording: instead of "the bridge is
  read-only" they now name the point and say which flag to turn on.

That is not a claim, it is a test file:
`bridge/niagara-ha/tests/test_inert_on_read_only.py`, 13 tests, which feed the
coordinator the exact payload your current add-on produces and assert each of
the points above. If any of them ever fails, this install stops being safe and
the suite says so.

**Do not update the add-on in the same sitting.** The integration is the part
that needs a real Home Assistant to verify. The add-on is the part that talks
to the building, and it belongs on the bench JACE first
([BENCH-RELEASE-TEST.md](BENCH-RELEASE-TEST.md)).

## Before you copy anything

Back up the folder you are about to replace. On a production instance this is
the whole rollback plan:

```powershell
Copy-Item -Recurse /config/custom_components/niagara /config/custom_components/niagara.bak.2026-12-07
```

**If you installed the integration through HACS**, know that HACS owns that
folder. It will show the integration as modified, and a later HACS update will
overwrite these files without asking. That is fine for a test — but it means
this install is not durable, so do not leave it in place and forget about it.

## Install

1. Unzip `niagara-integration-write.1.zip` so that `niagara/` lands at
   `/config/custom_components/niagara/` — replacing the folder's contents.
2. Check `/config/custom_components/niagara/manifest.json` says
   `"version": "3.34.0+write.1"`. That string is how you tell in the log
   which code is running.
3. **Restart Home Assistant** — Settings → System → top right → Restart.
   A config-entry reload is not enough: changed Python files are only
   re-imported on a restart.

## What to send me back

Four things, and the first two are the whole test.

**1. Any Niagara line in the log.** Settings → System → Logs → *Load full
logs*, then search `niagara`. Copy everything that matches, errors and
warnings especially. Clean looks like:

```
Loaded 1234 enabled points from add-on (5678 total, 42 device folders)
```

Anything containing `Traceback`, `Error setting up entry`,
`Error while setting up niagara platform`, `Platform niagara does not
generate unique IDs`, or `Unknown device class` is what I am looking for.

**2. The entity count, before and after.** Settings → Devices & Services →
Niagara BMS → the *N entities* link. If that number moved, I want to know by
how much — it should not have.

**3. That the new service is registered.** Developer Tools → Actions, search
`niagara`. `Niagara BMS: Release a held point` should be in the list, with
three fields. You can safely run it with nothing filled in; with nothing held
it answers:

```yaml
released: 0
results: {}
reason: Nothing to release. Name a path or an entity, or pass all: true ...
```

**4. Your Home Assistant version.** Settings → About. I checked the entity
contracts against 2025.4.4 and 2026.2.3; if yours is outside that, I want to
re-check against yours specifically.

## Rolling back

```powershell
Remove-Item -Recurse /config/custom_components/niagara
```

```powershell
Rename-Item /config/custom_components/niagara.bak.2026-12-07 niagara
```

Then restart Home Assistant. Nothing else in `/config` was touched — no entity
registry entries are removed by this fork, no config entry is migrated, and
the add-on was never modified.

## What this still does not prove

The controls themselves. With `allow_write` false everywhere, no `number`,
`switch` or `select` entity is created, so real Home Assistant never gets to
accept or reject one. This install proves the integration **loads, forwards
its platforms and registers its service** under a real Home Assistant, and
that it leaves your read-only setup alone.

Verifying the controls needs the new add-on and one point exported for
writing, which is the bench test — not production.
