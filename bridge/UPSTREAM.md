# Upstream

`bridge/` is a fork of [`rellis-erigon/Niagara--HA`](https://github.com/rellis-erigon/Niagara--HA),
MIT licensed — `LICENSE` is upstream's, kept as required.

| | |
|---|---|
| Forked from | `4e6c082278bd9f9a725b690b04c8ac3ce64cde41` ("Release 3.34.0: round readings to the point's own precision") |
| Forked on | 2026-12-07 |

**Upstream paths are preserved deliberately** (`niagara-ha/` for the add-on, `custom_components/niagara/`
for the integration) so a diff or a merge against upstream stays trivial. Do not reorganise them.

## Why this is a fork and not a pull request

Upstream is read-only **by explicit decision**, recorded in its own `PLAN-TWO-WAY.md` and dated 2026-10-07:
*"not being built… Do not start on it without that decision being revisited explicitly."* The reasoning was
sound for the architecture it assumed — a hold *above* the station's own logic, across 224 air conditioners.

This fork changes that assumption rather than disputing it: Home Assistant is given a reserved oBIX export
input **below** the station's logic, so a forgotten hold cannot stop the schedule working. See
[../docs/DECISION.md](../docs/DECISION.md).

If the write path proves out on real stations it is worth offering upstream, with the level argument as the
reason. Keeping the paths aligned is what makes that possible later.

## What this fork changes

Nothing of upstream's read path. The additions are:

- `niagara-ha/src/obix_client.py` — write, release and override over oBIX; export-descriptor discovery
- `niagara-ha/src/writer.py` — the safety rails every write passes through
- and, as they land, the write-capable HA platforms

Upstream's own note that its `climate` and `fan` entities already declare their features so that *"when
two-way control lands, the setters become real and no entity id or attribute name changes"* is taken at its
word: no entity id or attribute name changes here either.

## Test baseline

Upstream's own suite at the forked commit: **444 passed, 3 skipped, 9 failed** on Windows with Python
3.12. The 9 are pre-existing and platform-specific — `test_rescan.py` asserts that `/proc/nope/` is
unwritable, which is only true on Linux, and the eight `test_device_templates.py` failures reproduce
identically on an unmodified clone. Upstream's CI runs on ubuntu with 3.11, where they presumably pass.

So the baseline to hold is: **those 9 and no others.** After this fork's additions the same run gives
542 passed with the same 9 failures — the difference being exactly the 98 tests added here.
