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
# The script finds the Home Assistant config directory itself, because where
# it lives depends on where you are standing and getting it wrong is the
# easiest mistake here:
#
#   Terminal & SSH add-on   /homeassistant   -- and /config is the ADD-ON's
#                                               own config, a different
#                                               directory that looks right
#   Older add-on versions   /config
#   HA OS host shell        /mnt/data/supervisor/homeassistant
#
# It picks the first candidate that actually contains the integration, so it
# cannot install into a directory that merely exists. Override with CONFIG if
# your layout is unusual:
#
#     CONFIG=/somewhere/else sh install-niagara-write.sh
#
# On an instance that has never run this integration there is no installed
# copy to be a delta against, and the gate above has nothing to check. Say so
# and it will install the whole folder from scratch:
#
#     FRESH=1 sh install-niagara-write.sh
#
# That is a deliberate opt-in because the refusal is the point of the script:
# "no install found" is far more often the wrong config directory than a
# genuinely empty one.
#
# ROOT exists only so the script can be tested against a fake tree. Leave it
# unset on a real instance.

set -eu

ROOT="${ROOT:-}"

#: Where to look, in order. The add-on's /homeassistant comes first: on a
#: current add-on /config also exists but is the add-on's own config dir, so
#: looking there first would find nothing and report the wrong problem.
CANDIDATES="$ROOT/homeassistant $ROOT/config $ROOT/mnt/data/supervisor/homeassistant $ROOT/usr/share/hassio/homeassistant"

if [ -n "${CONFIG:-}" ]; then
    # Told explicitly: use it, and complain about that path rather than
    # quietly searching somewhere else.
    CONFIG="$CONFIG"
else
    CONFIG=""
    for candidate in $CANDIDATES; do
        if [ -f "$candidate/custom_components/niagara/manifest.json" ]; then
            CONFIG="$candidate"
            echo "Found the integration in $CONFIG."
            break
        fi
    done
    if [ -z "$CONFIG" ] && [ -n "${FRESH:-}" ]; then
        # Nothing to find, so fall back to what marks a Home Assistant config
        # directory at all. Only with FRESH: without it, an empty-looking
        # directory is a symptom, not a destination.
        for candidate in $CANDIDATES; do
            if [ -f "$candidate/configuration.yaml" ]; then
                CONFIG="$candidate"
                echo "No installed copy; FRESH is set, so installing into"
                echo "$CONFIG (it holds configuration.yaml)."
                break
            fi
        done
    fi
    if [ -z "$CONFIG" ]; then
        echo "REFUSED: could not find an installed Niagara integration." >&2
        echo "Looked for custom_components/niagara/manifest.json under:" >&2
        for candidate in $CANDIDATES; do
            echo "    $candidate" >&2
        done
        echo "Find it with:" >&2
        echo "    find / -type d -name custom_components 2>/dev/null" >&2
        echo "then pass the directory holding it:" >&2
        echo "    CONFIG=/your/config/dir sh $0" >&2
        if [ -z "${FRESH:-}" ]; then
            echo "If this instance has never run the Niagara integration, say so:" >&2
            echo "    FRESH=1 sh $0" >&2
        fi
        echo "Nothing was changed." >&2
        exit 1
    fi
fi

CC="$CONFIG/custom_components"

# The zip is wherever you put it, which is not necessarily the config dir --
# on the add-on, /config is the obvious place to upload to and is NOT where
# the integration lives.
if [ -n "${1:-}" ]; then
    ZIP="$1"
else
    ZIP=""
    for candidate in "$(dirname "$0")" "$ROOT/config" "$CONFIG" "$ROOT/root" "$ROOT/tmp"; do
        if [ -f "$candidate/niagara-write.1.zip" ]; then
            ZIP="$candidate/niagara-write.1.zip"
            break
        fi
    done
    [ -n "$ZIP" ] || ZIP="$CONFIG/niagara-write.1.zip"
fi
TARGET="$CC/niagara"
#: Deliberately NOT inside custom_components. Home Assistant treats every
#: directory in there with a manifest.json as an integration, so a backup
#: left beside the real one is a second copy of the same domain -- it gets
#: scanned, complained about in the log, and is exactly the kind of clutter
#: nobody looks for when something behaves oddly later.
BACKUP="$CONFIG/niagara.bak"
WANT_BEFORE="3.34.0"
#: Any build of this fork, rather than one pinned version. The point version
#: changes every time the code does, and a script that has to be edited in
#: step with it is a script that will one day refuse a correct install.
FORK_PREFIX="3.34.0+write."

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
if [ ! -d "$CC" ]; then
    # On an instance that has never had a custom integration this directory
    # does not exist yet, which is ordinary -- but only when the config dir
    # itself is real. Judge that by configuration.yaml, not by this.
    if [ -n "${FRESH:-}" ] && [ -f "$CONFIG/configuration.yaml" ]; then
        mkdir -p "$CC"
        echo "Created $CC (this instance had no custom integrations)."
    else
        die "$CC does not exist, so CONFIG=$CONFIG is not a Home
Assistant config directory. On the Terminal & SSH add-on it is /homeassistant;
/config there is the add-on's own config and only looks right."
    fi
fi
FRESH_INSTALL=no
if [ ! -f "$TARGET/manifest.json" ]; then
    # Nothing installed. Refuse unless told that is expected: the overwhelmingly
    # likely cause is the wrong config directory, and creating the folder there
    # would leave a second dead copy of the integration on the instance.
    [ -n "${FRESH:-}" ] || die "$TARGET has no manifest.json, so the Niagara
integration does not look installed here. Either CONFIG is the wrong directory,
or this instance has never run it -- if that is the case, say so:
    FRESH=1 sh $0"
    FRESH_INSTALL=yes
    before=""
    echo "Nothing installed at $TARGET; installing the whole integration."
else
    before="$(read_version "$TARGET/manifest.json")"
    [ -n "$before" ] || die "could not read a version from $TARGET/manifest.json."
fi

case "$before" in
    "")
        ;;
    "$WANT_BEFORE")
        echo "Installed version is $before, as expected."
        ;;
    "$FORK_PREFIX"*)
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

if [ "$FRESH_INSTALL" = yes ]; then
    echo "No backup made: there was no previous install to preserve."
elif [ -e "$BACKUP" ]; then
    # Never overwrite an existing backup: on a second run that would replace
    # the known-good copy with the already-modified one, leaving nothing to
    # roll back to.
    echo "Keeping the existing backup at $BACKUP."
elif [ "${before#"$FORK_PREFIX"}" != "$before" ]; then
    # Backing up a copy of what we are about to install preserves nothing and
    # only looks like safety. Say so rather than making a reassuring noise.
    echo "No backup made: $before is already this version, so there is"
    echo "nothing of yours in it to preserve."
else
    cp -r "$TARGET" "$BACKUP"
    echo "Backed up to $BACKUP (version $before)."
fi

# -- Unpack ------------------------------------------------------------------

unpack "$ZIP" "$CC"

after="$(read_version "$TARGET/manifest.json")"
if [ "${after#"$FORK_PREFIX"}" = "$after" ]; then
    echo "WARNING: manifest now reads '$after', expected $FORK_PREFIX*." >&2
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
if [ "$FRESH_INSTALL" = yes ]; then
    echo
    echo "Then add it: Settings > Devices & Services > Add integration >"
    echo "Niagara BMS. It will ask for the add-on's address."
fi
echo
if [ -d "$BACKUP" ]; then
    echo "To roll back:"
    echo "  rm -rf $TARGET && mv $BACKUP $TARGET"
else
    echo "There is no backup to roll back to -- see above for why."
fi
