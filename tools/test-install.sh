#!/bin/sh
# Exercise install-niagara-write.sh against a fake /config.
#
#     sh tools/test-install.sh tools/install-niagara-write.sh dist/niagara-write.1.zip
#
# The script runs on somebody's production Home Assistant, so the paths that
# matter are the ones where it must NOT act: a version it does not recognise,
# a missing zip, a second run that would otherwise overwrite the only good
# backup with the already-modified copy. Those are the tests worth having.
set -u

SCRIPT="$1"
ZIP="$2"
PASS=0
FAIL=0

# Read from the zip rather than written here, so bumping the point version
# does not quietly turn these into tests of a stale literal.
# No backslashes in the pattern on purpose: a sed backreference written
# through a heredoc is how this line arrived carrying a literal 0x01,
# which still runs and silently matches nothing.
FORK_VERSION=$(unzip -p "$2" niagara/manifest.json | grep '"version"' | cut -d'"' -f4)
echo "testing against fork version $FORK_VERSION"

check() {
    if [ "$2" = "$3" ]; then
        PASS=$((PASS + 1))
        echo "  ok    $1"
    else
        FAIL=$((FAIL + 1))
        echo "  FAIL  $1 (got '$2', wanted '$3')"
    fi
}

make_fake() {
    # $1 = root, $2 = version to pretend is installed
    rm -rf "$1"
    mkdir -p "$1/config/custom_components/niagara/translations"
    printf '{\n  "domain": "niagara",\n  "version": "%s"\n}\n' "$2" \
        > "$1/config/custom_components/niagara/manifest.json"
    # A file the zip does not carry, to prove an unrelated file survives.
    echo "mine" > "$1/config/custom_components/niagara/local_note.txt"
    echo "old sensor" > "$1/config/custom_components/niagara/sensor.py"
    cp "$ZIP" "$1/config/niagara-write.1.zip"
}

version_of() {
    sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$1" | head -n 1
}

echo "1. a wrong installed version is refused"
R=$(mktemp -d)
make_fake "$R" "3.40.1"
out=$(ROOT="$R" sh "$SCRIPT" 2>&1); rc=$?
check "exits non-zero" "$rc" "1"
check "says REFUSED" "$(echo "$out" | grep -c REFUSED)" "1"
check "names the version found" "$(echo "$out" | grep -q "3.40.1" && echo yes || echo no)" "yes"
check "made no backup" "$([ -e "$R/config/niagara.bak" ] && echo yes || echo no)" "no"
check "left the manifest alone" "$(version_of "$R/config/custom_components/niagara/manifest.json")" "3.40.1"
check "did not add control.py" "$([ -f "$R/config/custom_components/niagara/control.py" ] && echo yes || echo no)" "no"
rm -rf "$R"

echo "2. the expected version installs"
R=$(mktemp -d)
make_fake "$R" "3.34.0"
out=$(ROOT="$R" sh "$SCRIPT" 2>&1); rc=$?
check "exits zero" "$rc" "0"
check "manifest is now write.1" "$(version_of "$R/config/custom_components/niagara/manifest.json")" "$FORK_VERSION"
check "backup exists" "$([ -d "$R/config/niagara.bak" ] && echo yes || echo no)" "yes"
check "backup holds the old version" "$(version_of "$R/config/niagara.bak/manifest.json")" "3.34.0"
check "backup is NOT inside custom_components" "$([ -e "$R/config/custom_components/niagara.bak" ] && echo yes || echo no)" "no"
for f in control.py number.py switch.py select.py; do
    check "placed $f" "$([ -f "$R/config/custom_components/niagara/$f" ] && echo yes || echo no)" "yes"
done
check "replaced sensor.py" "$([ "$(cat "$R/config/custom_components/niagara/sensor.py")" = "old sensor" ] && echo stale || echo new)" "new"
check "left an unrelated file alone" "$(cat "$R/config/custom_components/niagara/local_note.txt")" "mine"
check "did not scatter files beside the folder" "$([ -f "$R/config/custom_components/manifest.json" ] && echo yes || echo no)" "no"
check "tells you to restart" "$(echo "$out" | grep -ci 'restart Home Assistant')" "1"

echo "3. a second run keeps the original backup"
echo "tampered" > "$R/config/niagara.bak/manifest.json"
cp "$ZIP" "$R/config/niagara-write.1.zip"
out=$(ROOT="$R" sh "$SCRIPT" 2>&1); rc=$?
check "exits zero on re-run" "$rc" "0"
check "says it is re-installing" "$(echo "$out" | grep -ci 're-installing')" "1"
check "kept the existing backup" "$(cat "$R/config/niagara.bak/manifest.json")" "tampered"
rm -rf "$R"

echo "4. a missing zip is refused before anything is touched"
R=$(mktemp -d)
make_fake "$R" "3.34.0"
rm "$R/config/niagara-write.1.zip"
out=$(ROOT="$R" sh "$SCRIPT" 2>&1); rc=$?
check "exits non-zero" "$rc" "1"
check "says REFUSED" "$(echo "$out" | grep -c REFUSED)" "1"
check "made no backup" "$([ -e "$R/config/niagara.bak" ] && echo yes || echo no)" "no"
rm -rf "$R"

echo "5. a config dir with no niagara folder is refused"
R=$(mktemp -d)
mkdir -p "$R/config/custom_components"
cp "$ZIP" "$R/config/niagara-write.1.zip"
out=$(ROOT="$R" sh "$SCRIPT" 2>&1); rc=$?
check "exits non-zero" "$rc" "1"
check "did not create the folder" "$([ -e "$R/config/custom_components/niagara" ] && echo yes || echo no)" "no"
rm -rf "$R"

echo "6. CONFIG points it at a config dir that is not /config"
# The Home Assistant OS host shell has no /config at all; the real directory
# is /mnt/data/supervisor/homeassistant. Same shape, different path.
R=$(mktemp -d)
mkdir -p "$R/mnt/data/supervisor/homeassistant/custom_components/niagara"
printf '{\n  "version": "3.34.0"\n}\n' \
    > "$R/mnt/data/supervisor/homeassistant/custom_components/niagara/manifest.json"
cp "$ZIP" "$R/niagara-write.1.zip"
out=$(CONFIG="$R/mnt/data/supervisor/homeassistant" sh "$SCRIPT" "$R/niagara-write.1.zip" 2>&1); rc=$?
HApath="$R/mnt/data/supervisor/homeassistant/custom_components/niagara"
check "exits zero" "$rc" "0"
check "installed there" "$(version_of "$HApath/manifest.json")" "$FORK_VERSION"
check "placed control.py there" "$([ -f "$HApath/control.py" ] && echo yes || echo no)" "yes"
check "backed up there" "$([ -d "$R/mnt/data/supervisor/homeassistant/niagara.bak" ] && echo yes || echo no)" "yes"
check "did not touch any /config" "$([ -e "$R/config" ] && echo yes || echo no)" "no"
rm -rf "$R"

echo "7. an explicit CONFIG that is wrong names the likely right one"
# The mistake this message exists for: on a current add-on /config is the
# ADD-ON's config directory and looks entirely plausible, while the Home
# Assistant one is /homeassistant.
R=$(mktemp -d)
mkdir -p "$R/nowhere"
cp "$ZIP" "$R/niagara-write.1.zip"
out=$(CONFIG="$R/nowhere" sh "$SCRIPT" "$R/niagara-write.1.zip" 2>&1); rc=$?
check "exits non-zero" "$rc" "1"
check "names /homeassistant" "$(echo "$out" | grep -q '/homeassistant' && echo yes || echo no)" "yes"
check "says /config only looks right" "$(echo "$out" | grep -q "add-on's own config" && echo yes || echo no)" "yes"
rm -rf "$R"

echo "8. with the integration nowhere, it lists where it looked"
R=$(mktemp -d)
mkdir -p "$R/config" "$R/homeassistant"
cp "$ZIP" "$R/niagara-write.1.zip"
out=$(ROOT="$R" sh "$SCRIPT" "$R/niagara-write.1.zip" 2>&1); rc=$?
check "exits non-zero" "$rc" "1"
check "lists the candidates" "$(echo "$out" | grep -c "$R/")" "4"
check "offers a way to search" "$(echo "$out" | grep -q 'find / -type d -name custom_components' && echo yes || echo no)" "yes"
check "created nothing" "$([ -e "$R/config/custom_components" ] && echo yes || echo no)" "no"
rm -rf "$R"

echo "9. detection prefers /homeassistant over the add-on's own /config"
# Both exist on a current add-on. Only one holds the integration, and
# picking by existence rather than by content would pick the wrong one.
R=$(mktemp -d)
mkdir -p "$R/config/custom_components" "$R/homeassistant/custom_components/niagara"
printf '{
  "version": "3.34.0"
}
'     > "$R/homeassistant/custom_components/niagara/manifest.json"
cp "$ZIP" "$R/niagara-write.1.zip"
out=$(ROOT="$R" sh "$SCRIPT" "$R/niagara-write.1.zip" 2>&1); rc=$?
check "exits zero" "$rc" "0"
check "installed into /homeassistant" "$(version_of "$R/homeassistant/custom_components/niagara/manifest.json")" "$FORK_VERSION"
check "left the add-on config alone" "$([ -e "$R/config/custom_components/niagara" ] && echo yes || echo no)" "no"
rm -rf "$R"

echo "10. re-installing over the same version makes no pretend backup"
# Copying what you are about to install preserves nothing. Saying "backed
# up" anyway is worse than saying nothing: it invites a rollback that would
# restore the very code you were trying to get rid of.
R=$(mktemp -d)
make_fake "$R" "$FORK_VERSION"
out=$(ROOT="$R" sh "$SCRIPT" 2>&1); rc=$?
check "exits zero" "$rc" "0"
check "made no backup" "$([ -e "$R/config/niagara.bak" ] && echo yes || echo no)" "no"
check "says nothing to preserve" "$(echo "$out" | grep -q 'nothing of yours' && echo yes || echo no)" "yes"
check "does not offer a rollback" "$(echo "$out" | grep -q 'To roll back' && echo yes || echo no)" "no"
rm -rf "$R"

echo "11. FRESH=1 installs where nothing is installed yet"
# The case that matters for the stub test: an instance that has never run the
# integration at all. The zip carries the whole folder, so this is a complete
# install, not a delta -- but it has to be asked for, because "nothing found"
# is far more often the wrong config directory.
R=$(mktemp -d)
mkdir -p "$R/homeassistant/custom_components"
touch "$R/homeassistant/configuration.yaml"
cp "$ZIP" "$R/niagara-write.1.zip"
out=$(ROOT="$R" FRESH=1 sh "$SCRIPT" "$R/niagara-write.1.zip" 2>&1); rc=$?
N="$R/homeassistant/custom_components/niagara"
check "exits zero" "$rc" "0"
check "installed the fork" "$(version_of "$N/manifest.json")" "$FORK_VERSION"
check "placed control.py" "$([ -f "$N/control.py" ] && echo yes || echo no)" "yes"
check "placed the read-path files too" "$([ -f "$N/sensor.py" ] && echo yes || echo no)" "yes"
check "made no backup" "$([ -e "$R/homeassistant/niagara.bak" ] && echo yes || echo no)" "no"
check "says why there is no backup" "$(echo "$out" | grep -q 'no previous install' && echo yes || echo no)" "yes"
check "tells you to add the integration" "$(echo "$out" | grep -ci 'Add integration')" "1"
rm -rf "$R"

echo "12. FRESH=1 finds a config dir by configuration.yaml, not by existing"
# Both candidates exist and neither holds the integration. Only one is a Home
# Assistant config directory, and picking the other would plant a dead copy.
R=$(mktemp -d)
mkdir -p "$R/config/custom_components" "$R/homeassistant/custom_components"
touch "$R/homeassistant/configuration.yaml"
cp "$ZIP" "$R/niagara-write.1.zip"
out=$(ROOT="$R" FRESH=1 sh "$SCRIPT" "$R/niagara-write.1.zip" 2>&1); rc=$?
check "exits zero" "$rc" "0"
check "installed into /homeassistant" "$(version_of "$R/homeassistant/custom_components/niagara/manifest.json")" "$FORK_VERSION"
check "left the add-on config alone" "$([ -e "$R/config/custom_components/niagara" ] && echo yes || echo no)" "no"
rm -rf "$R"

echo "13. without FRESH, an empty instance is still refused -- and says so"
# The refusal has to name the way out, or it reads as "this cannot be done".
R=$(mktemp -d)
mkdir -p "$R/homeassistant/custom_components"
touch "$R/homeassistant/configuration.yaml"
cp "$ZIP" "$R/niagara-write.1.zip"
out=$(ROOT="$R" sh "$SCRIPT" "$R/niagara-write.1.zip" 2>&1); rc=$?
check "exits non-zero" "$rc" "1"
check "mentions FRESH=1" "$(echo "$out" | grep -c 'FRESH=1')" "1"
check "created nothing" "$([ -e "$R/homeassistant/custom_components/niagara" ] && echo yes || echo no)" "no"
rm -rf "$R"

echo "14. FRESH=1 over an existing install behaves like an ordinary upgrade"
# FRESH only relaxes "must already exist". It must not skip the version gate,
# or a stray FRESH in somebody's shell history would overwrite a newer copy.
R=$(mktemp -d)
make_fake "$R" "3.40.1"
out=$(ROOT="$R" FRESH=1 sh "$SCRIPT" 2>&1); rc=$?
check "still refuses a newer version" "$rc" "1"
check "says REFUSED" "$(echo "$out" | grep -c REFUSED)" "1"
check "left the manifest alone" "$(version_of "$R/config/custom_components/niagara/manifest.json")" "3.40.1"
rm -rf "$R"

echo "15. FRESH=1 over the expected version still backs up"
R=$(mktemp -d)
make_fake "$R" "3.34.0"
out=$(ROOT="$R" FRESH=1 sh "$SCRIPT" 2>&1); rc=$?
check "exits zero" "$rc" "0"
check "backed up the old copy" "$(version_of "$R/config/niagara.bak/manifest.json")" "3.34.0"
rm -rf "$R"

echo "16. FRESH=1 creates custom_components when the instance has none"
# A Home Assistant that has never installed a custom integration has no such
# directory. That is normal, and must not read as the wrong config dir.
R=$(mktemp -d)
mkdir -p "$R/homeassistant"
touch "$R/homeassistant/configuration.yaml"
cp "$ZIP" "$R/niagara-write.1.zip"
out=$(ROOT="$R" FRESH=1 sh "$SCRIPT" "$R/niagara-write.1.zip" 2>&1); rc=$?
check "exits zero" "$rc" "0"
check "created the directory" "$([ -d "$R/homeassistant/custom_components" ] && echo yes || echo no)" "yes"
check "installed into it" "$(version_of "$R/homeassistant/custom_components/niagara/manifest.json")" "$FORK_VERSION"
check "said it created it" "$(echo "$out" | grep -ci 'Created')" "1"
rm -rf "$R"

echo "17. a directory with no configuration.yaml is refused even with FRESH"
# The guard that keeps the one above from turning into "create anything,
# anywhere". A bare CONFIG typo must not become a new directory tree.
R=$(mktemp -d)
mkdir -p "$R/not-home-assistant"
cp "$ZIP" "$R/niagara-write.1.zip"
out=$(CONFIG="$R/not-home-assistant" FRESH=1 sh "$SCRIPT" "$R/niagara-write.1.zip" 2>&1); rc=$?
check "exits non-zero" "$rc" "1"
check "created nothing" "$([ -e "$R/not-home-assistant/custom_components" ] && echo yes || echo no)" "no"
rm -rf "$R"

echo
echo "$PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
