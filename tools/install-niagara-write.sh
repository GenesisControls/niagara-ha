#!/bin/sh
# Install the write-capable Niagara integration on a Home Assistant instance.
#
# Run it in the Terminal & SSH add-on:
#
#     sh /config/install-niagara-write.sh
#
# What it will not do: overwrite an installed copy that is not upstream
# 3.34.0. These files are a delta against that version, so on anything newer
# the unpack would be a downgrade -- throwing away upstream fixes already in
# place on a production instance. The check is the reason this script exists
# rather than four commands you have to remember the order of.
#
# It also will not restart Home Assistant. That is your call, and it needs to
# be a deliberate one.
#
# Where the config directory is depends on which shell you got:
#
#   Terminal & SSH add-on   /config          (the default; nothing to set)
#   HA OS host shell        /mnt/data/supervisor/homeassistant
#
# On the host shell there is no /config, so point CONFIG at the real path:
#
#     CONFIG=/mnt/data/supervisor/homeassistant sh install-niagara-write.sh
#
# ROOT exists only so the script can be tested against a fake tree. Leave it
# unset on a real instance.

set -eu

ROOT="${ROOT:-}"
CONFIG="${CONFIG:-$ROOT/config}"
ZIP="${1:-$CONFIG/niagara-write.1.zip}"
CC="$CONFIG/custom_components"
TARGET="$CC/niagara"
BACKUP="$CC/niagara.bak"
WANT_BEFORE="3.34.0"
WANT_AFTER="3.34.0+write.1"

die() {
    echo "REFUSED: $1" >&2
    echo "Nothing was changed." >&2
    exit 1
}

read_version() {
    # The version out of a manifest.json, without needing a JSON parser.
    sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$1" | head -n 1
}

# -- Everything is checked before anything is touched ------------------------

[ -f "$ZIP" ] || die "no zip at $ZIP. Upload it to /config/ first."
[ -d "$CC" ] || die "$CC does not exist.
If this is the Home Assistant OS host shell rather than the Terminal & SSH
add-on, the config directory is somewhere else. Try:
    CONFIG=/mnt/data/supervisor/homeassistant sh $0"
[ -d "$TARGET" ] || die "$TARGET does not exist. The Niagara integration does
not look installed here, and this script only updates an existing install."
[ -f "$TARGET/manifest.json" ] || die "$TARGET has no manifest.json."

before="$(read_version "$TARGET/manifest.json")"
[ -n "$before" ] || die "could not read a version from $TARGET/manifest.json."

case "$before" in
    "$WANT_BEFORE")
        echo "Installed version is $before, as expected."
        ;;
    "$WANT_AFTER")
        echo "Version $before is already installed; re-installing over it."
        ;;
    *)
        die "installed version is $before, not $WANT_BEFORE.
These files are a delta against $WANT_BEFORE. Unpacking them over $before
would downgrade it and discard upstream fixes you currently have.
Tell Claude the version above and it will rebase onto yours."
        ;;
esac

# Pick an unpacker now, so a missing tool is reported before the backup runs
# rather than halfway through.
if command -v unzip >/dev/null 2>&1; then
    unpack() { unzip -o -q "$1" -d "$2"; }
elif command -v busybox >/dev/null 2>&1 && busybox unzip 2>&1 | grep -qi usage; then
    unpack() { busybox unzip -o -q "$1" -d "$2"; }
elif command -v python3 >/dev/null 2>&1; then
    unpack() { python3 -m zipfile -e "$1" "$2"; }
else
    die "no unzip, busybox unzip or python3 in this container, so the zip
cannot be unpacked here. Ask Claude for the 12 individual files instead."
fi

# -- Back up, once ----------------------------------------------------------

if [ -e "$BACKUP" ]; then
    # Never overwrite an existing backup: on a second run that would replace
    # the known-good copy with the already-modified one, leaving nothing to
    # roll back to.
    echo "Keeping the existing backup at $BACKUP."
else
    cp -r "$TARGET" "$BACKUP"
    echo "Backed up to $BACKUP (version $before)."
fi

# -- Unpack ------------------------------------------------------------------

unpack "$ZIP" "$CC"

after="$(read_version "$TARGET/manifest.json")"
if [ "$after" != "$WANT_AFTER" ]; then
    echo "WARNING: manifest now reads '$after', expected '$WANT_AFTER'." >&2
    echo "The unpack may not have gone where it should. Your backup is at" >&2
    echo "$BACKUP." >&2
    exit 1
fi

# The four files that did not exist before. A missing one here is the mistake
# worth catching now rather than as a ModuleNotFoundError after a restart.
missing=""
for f in control.py number.py switch.py select.py; do
    [ -f "$TARGET/$f" ] || missing="$missing $f"
done
if [ -n "$missing" ]; then
    echo "WARNING: these new files are missing:$missing" >&2
    exit 1
fi

echo
echo "Installed $after."
echo "  backup:  $BACKUP"
echo "  zip:     $ZIP  (delete it when you are happy)"
echo
echo "Now restart Home Assistant: Settings > System > top right > Restart."
echo "A config-entry reload is not enough; changed Python is only re-imported"
echo "on a restart."
echo
echo "To roll back:"
echo "  rm -rf $TARGET && mv $BACKUP $TARGET"
