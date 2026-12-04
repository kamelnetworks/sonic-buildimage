#!/bin/bash
#
# Unit tests for the functions in config-setup. Run: bash test_config_setup.sh
#
# Only the function definitions are sourced; everything after
# "# read SONiC immutable variables" needs a running switch.

set -eo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SCRIPT="${SCRIPT_DIR}/config-setup"
SOURCE_SCRIPT="$(mktemp)"
CONFIG_CALL_LOG="$(mktemp)"
FAKE_DIR="$(mktemp -d)"
trap 'rm -rf "${SOURCE_SCRIPT}" "${CONFIG_CALL_LOG}" "${FAKE_DIR}"' EXIT

sed '/^# read SONiC immutable variables$/,$d' "$SCRIPT" > "$SOURCE_SCRIPT"
# shellcheck source=/dev/null
source "$SOURCE_SCRIPT"

assert_eq() {
    local description="$1"
    local expected="$2"
    local actual="$3"
    if [[ "$expected" != "$actual" ]]; then
        echo "FAIL: ${description}: expected '${expected}', got '${actual}'" >&2
        exit 1
    fi
}

logger() {
    :
}

# CONFIG_DB of the fake switch, as the JSON sonic-cfggen --print-data prints.
FAKE_CONFIG_DB="${FAKE_DIR}/configdb.json"
echo '{}' > "$FAKE_CONFIG_DB"

# Failure injection for the CONFIG_DB export: "nonzero" makes sonic-cfggen
# return an error, "invalid" makes it print malformed JSON, and a namespace
# name fails only that namespace.
CONFIG_EXPORT_FAIL=""

# "sonic-cfggen -n asicN -d --print-data" prints ${FAKE_DIR}/configdb_asicN.json.
sonic-cfggen() {
    local namespace=""
    while [[ $# -gt 0 ]]; do
        [[ "$1" == "-n" ]] && namespace="$2"
        shift
    done
    if [[ "${CONFIG_EXPORT_FAIL}" == "nonzero" ]] || \
       [[ -n "${CONFIG_EXPORT_FAIL}" && "${CONFIG_EXPORT_FAIL}" == "$namespace" ]]; then
        echo '{"PORT":' >&2
        return 1
    fi
    if [[ "${CONFIG_EXPORT_FAIL}" == "invalid" ]]; then
        echo '{"PORT":'
        return 0
    fi
    if [[ "${CONFIG_EXPORT_FAIL}" == "multiple" ]]; then
        printf '{}\n{}\n'
        return 0
    fi
    if [[ -n "$namespace" ]]; then
        cat "${FAKE_DIR}/configdb_${namespace}.json"
    else
        cat "$FAKE_CONFIG_DB"
    fi
}

# db_migrator.py -o migrate as far as these tests are concerned: drop
# valid_speeds from PORT (sonic-utilities patch 0004), clamp a VLAN mtu above
# the Bridge's 9100 (sonic-utilities patch 0006, #174), and set the schema
# version.
fake_db_migrator() {
    echo "db_migrator.py -o migrate" >> "$CONFIG_CALL_LOG"
    jq 'if .PORT then .PORT |= map_values(del(.valid_speeds)) else . end
        | if .VLAN then .VLAN |= with_entries(.value |= (if has("mtu") and (((.mtu | tonumber?) // 0) > 9100) then .mtu = "9100" else . end)) else . end
        | .VERSIONS.DATABASE.VERSION = "version_202605_01"' \
        "$FAKE_CONFIG_DB" > "${FAKE_CONFIG_DB}.new"
    mv "${FAKE_CONFIG_DB}.new" "$FAKE_CONFIG_DB"
}

# Stub of the sonic-utilities "config" command. CONFIG_RELOAD_VALID=0 makes
# "config reload" fail the way it does when config_db.json fails YANG
# validation, unless -f is given and no file name is given (the only form
# in which -f skips the validation). CONFIG_RELOAD_VALID=file fails it only
# when the file has a PORT valid_speeds field (#136) or a VLAN mtu above
# 9100 (#174); there a successful reload loads the file into the fake
# CONFIG_DB and then runs db_migrator on it, as the real command does
# (migrate_db_to_lastest at the end of reload() in sonic-utilities
# config/main.py), and "config save" writes the fake CONFIG_DB back to
# CONFIG_DB_JSON. CONFIG_RELOAD_VALID=never fails every reload, -f or not.
config() {
    printf '%s\n' "$*" >> "$CONFIG_CALL_LOG"
    if [[ "$1" == "save" ]]; then
        [[ "${CONFIG_RELOAD_VALID}" == "file" ]] && cp "$FAKE_CONFIG_DB" "$CONFIG_DB_JSON"
        return 0
    fi
    [[ "$1" == "reload" ]] || return 0
    [[ "${CONFIG_RELOAD_VALID}" == "1" ]] && return 0
    if [[ "${CONFIG_RELOAD_VALID}" == "never" ]]; then
        echo "Aborted!"
        return 1
    fi
    local force=0 filename=""
    local arg
    for arg in "${@:2}"; do
        case "$arg" in
            -f|--force) force=1 ;;
            -*) ;;
            *) filename="$arg" ;;
        esac
    done
    if [[ "${CONFIG_RELOAD_VALID}" == "file" ]]; then
        if [[ $force == 1 && -z "$filename" ]] || \
           ! jq -e '([.PORT[]? | has("valid_speeds")] | any) or
                    ([.VLAN[]? | select((((.mtu // "0") | tonumber?) // 0) > 9100)] | length > 0)' \
               "${filename:-$CONFIG_DB_JSON}" > /dev/null; then
            cp "${filename:-$CONFIG_DB_JSON}" "$FAKE_CONFIG_DB"
            fake_db_migrator
            return 0
        fi
        echo "Legacy PORT valid_speeds or VLAN mtu above 9100 fails YANG validation!"
        echo "Aborted!"
        return 1
    fi
    if [[ $force == 1 && -z "$filename" ]]; then
        return 0
    fi
    echo "/etc/sonic/config_db.json fails YANG validation! Error: Data Loading Failed"
    echo "Aborted!"
    return 1
}

run_reload_configdb() {
    : > "$CONFIG_CALL_LOG"
    set +e
    reload_configdb "$@" > /dev/null
    RC=$?
    set -e
}

# A valid config is loaded with validation, in one call.
CONFIG_RELOAD_VALID=1
run_reload_configdb
assert_eq "valid config: exit status" 0 "$RC"
assert_eq "valid config: calls" "reload -y -n" "$(cat "$CONFIG_CALL_LOG")"

# The image-upgrade migration path (no file name): a config that fails YANG
# validation is loaded anyway with -f instead of leaving the switch unconfigured.
CONFIG_RELOAD_VALID=0
run_reload_configdb
assert_eq "invalid config, migration: exit status" 0 "$RC"
assert_eq "invalid config, migration: calls" $'reload -y -n\nreload -y -n -f' "$(cat "$CONFIG_CALL_LOG")"

# With an explicit file (factory / ZTP config) -f does not skip validation,
# so the failure is reported without a retry.
CONFIG_RELOAD_VALID=0
run_reload_configdb /etc/sonic/config_db.json
assert_eq "invalid config, explicit file: exit status" 1 "$RC"
assert_eq "invalid config, explicit file: calls" "reload /etc/sonic/config_db.json -y -n" "$(cat "$CONFIG_CALL_LOG")"

# Image-upgrade migration (do_config_migration) with a config_db.json from the
# old image. CONFIG_DB_JSON points at a temporary file; /etc/sonic/old_config
# doesn't exist here, so nothing is copied. The pending-migration and
# pending-save flags are files in FAKE_DIR so the tests can check whether a
# failure keeps them.
CONFIG_DB_JSON="${FAKE_DIR}/config_db.json"
PENDING_CONFIG_MIGRATION_FLAG="${FAKE_DIR}/pending_config_migration"
PENDING_CONFIG_SAVE_FLAG="${FAKE_DIR}/pending_config_save"
WARM_BOOT=false
NUM_ASIC=1

CONFIG_DB_PATH="${FAKE_DIR}/"
CONFIG_COPY_LOG="${FAKE_DIR}/config-copies.log"
FAKE_OLD_CONFIG="${FAKE_DIR}/old_config"

# Failure injection for persisting the save-retry marker: touch fails to
# create it and mv fails to rename the migration marker over it. The script's
# other touch and mv calls still use the real commands.
MARKER_TRANSITION_FAIL=false
touch() {
    if [[ "$MARKER_TRANSITION_FAIL" == "true" && "$1" == "$PENDING_CONFIG_SAVE_FLAG" ]]; then
        return 1
    fi
    command touch "$@"
}
mv() {
    if [[ "$MARKER_TRANSITION_FAIL" == "true" && "$1" == "-f" && \
          "$2" == "$PENDING_CONFIG_MIGRATION_FLAG" && "$3" == "$PENDING_CONFIG_SAVE_FLAG" ]]; then
        return 1
    fi
    command mv "$@"
}

# Copy config_db.json from a fake /etc/sonic/old_config and log each copy, so
# the retry tests can prove the old config is not replayed.
copy_config_files_and_directories() {
    local name

    for name in "$@"; do
        if [[ "$name" == "config_db.json" && -f "${FAKE_OLD_CONFIG}/${name}" ]]; then
            cp -a "${FAKE_OLD_CONFIG}/${name}" "$CONFIG_DB_JSON"
            echo "$name" >> "$CONFIG_COPY_LOG"
        fi
    done
}

# The real do_db_migration runs /usr/local/bin/db_migrator.py and sets
# CONFIG_DB_INITIALIZED with sonic-db-cli.
do_db_migration() {
    fake_db_migrator
}

run_config_migration() {
    : > "$CONFIG_CALL_LOG"
    set +e
    ( do_config_migration > /dev/null )
    RC=$?
    set -e
}

# Run do_config_migration with the pending flag set, as boot_config does.
run_config_migration_with_pending_flag() {
    touch "$PENDING_CONFIG_MIGRATION_FLAG"
    run_config_migration
}

# boot_config only calls do_config_migration when a pending flag is set.
run_boot_migration_if_pending() {
    if [[ -e "$PENDING_CONFIG_MIGRATION_FLAG" || -e "$PENDING_CONFIG_SAVE_FLAG" ]]; then
        run_config_migration
    fi
}

# #136 with the #96 fallback: the old file has valid_speeds, so it is loaded
# with -f. "config reload" itself already migrates CONFIG_DB, so by the time
# config-setup runs do_db_migration there is nothing left to change; the save
# must still happen because CONFIG_DB no longer matches the file. Then the
# next "config reload" by hand passes without any manual step.
CONFIG_RELOAD_VALID=file
echo '{
    "PORT": {
        "Ethernet0": {"lanes": "1,2,3,4", "speed": "100000", "valid_speeds": "100000,40000", "admin_status": "up"},
        "Ethernet4": {"lanes": "5,6,7,8", "speed": "40000", "valid_speeds": "100000,40000"}
    },
    "VERSIONS": {"DATABASE": {"VERSION": "version_202605_01"}}
}' > "$CONFIG_DB_JSON"
run_config_migration_with_pending_flag
assert_eq "valid_speeds upgrade: exit status" 0 "$RC"
assert_eq "valid_speeds upgrade: calls" \
    $'reload -y -n\nreload -y -n -f\ndb_migrator.py -o migrate\ndb_migrator.py -o migrate' \
    "$(cat "$CONFIG_CALL_LOG")"
assert_eq "valid_speeds upgrade: field left in saved file" false \
    "$(jq '[.PORT[] | has("valid_speeds")] | any' "$CONFIG_DB_JSON")"
assert_eq "valid_speeds upgrade: other fields kept" '"up"' \
    "$(jq '.PORT.Ethernet0.admin_status' "$CONFIG_DB_JSON")"
set +e; config reload -y > /dev/null; RC=$?; set -e
assert_eq "valid_speeds upgrade: later config reload" 0 "$RC"
assert_eq "valid_speeds upgrade: pending flag cleared" missing \
    "$([ -e "$PENDING_CONFIG_MIGRATION_FLAG" ] && echo present || echo missing)"

# #174 with the #96 fallback: the old file has a VLAN mtu of 9216, the
# largest value sonic-vlan.yang used to allow, so it is loaded with -f.
# "config reload" itself already migrates CONFIG_DB, so by the time
# config-setup runs do_db_migration there is nothing left to clamp; the save
# must still happen because CONFIG_DB no longer matches the file. Then the
# next "config reload" by hand passes without any manual step, and the rest
# of the VLAN entry and the in-range VLAN are kept.
CONFIG_RELOAD_VALID=file
echo '{
    "VLAN": {
        "Vlan100": {"vlanid": "100", "mtu": "9216"},
        "Vlan200": {"vlanid": "200", "mtu": "9000"}
    },
    "VERSIONS": {"DATABASE": {"VERSION": "version_202605_01"}}
}' > "$CONFIG_DB_JSON"
run_config_migration_with_pending_flag
assert_eq "vlan mtu upgrade: exit status" 0 "$RC"
assert_eq "vlan mtu upgrade: calls" \
    $'reload -y -n\nreload -y -n -f\ndb_migrator.py -o migrate\ndb_migrator.py -o migrate' \
    "$(cat "$CONFIG_CALL_LOG")"
assert_eq "vlan mtu upgrade: mtu in saved file" '"9100"' "$(jq '.VLAN.Vlan100.mtu' "$CONFIG_DB_JSON")"
assert_eq "vlan mtu upgrade: in-range mtu kept" '"9000"' "$(jq '.VLAN.Vlan200.mtu' "$CONFIG_DB_JSON")"
assert_eq "vlan mtu upgrade: other fields kept" '"100"' "$(jq '.VLAN.Vlan100.vlanid' "$CONFIG_DB_JSON")"
set +e; config reload -y > /dev/null; RC=$?; set -e
assert_eq "vlan mtu upgrade: later config reload" 0 "$RC"
assert_eq "vlan mtu upgrade: pending flags cleared" "missing missing" \
    "$([ -e "$PENDING_CONFIG_MIGRATION_FLAG" ] && echo present || echo missing) $([ -e "$PENDING_CONFIG_SAVE_FLAG" ] && echo present || echo missing)"

# A config the migrator doesn't change is not saved, so the upgrade leaves
# the operator's file as it was, even if its key order and formatting differ
# from what "config save" would write.
echo '{"VERSIONS": {"DATABASE": {"VERSION": "version_202605_01"}},
"PORT": {"Ethernet4": {"speed": "40000", "lanes": "5,6,7,8"},
"Ethernet0": {"speed": "100000", "lanes": "1,2,3,4", "admin_status": "up"}}}' > "$CONFIG_DB_JSON"
cp "$CONFIG_DB_JSON" "${FAKE_DIR}/clean.json"
run_config_migration
assert_eq "clean upgrade: exit status" 0 "$RC"
assert_eq "clean upgrade: calls" $'reload -y -n\ndb_migrator.py -o migrate\ndb_migrator.py -o migrate' \
    "$(cat "$CONFIG_CALL_LOG")"
assert_eq "clean upgrade: file unchanged" "" "$(cmp "$CONFIG_DB_JSON" "${FAKE_DIR}/clean.json" 2>&1)"

# A VLAN config the migrator doesn't change is not saved. A VLAN mtu of
# exactly 9100 is valid, and key order/formatting differences alone are not a
# reason to rewrite the operator's file.
echo '{"VERSIONS": {"DATABASE": {"VERSION": "version_202605_01"}},
"VLAN": {"Vlan200": {"mtu": "9000", "vlanid": "200"},
"Vlan100": {"vlanid": "100", "mtu": "9100"}}}' > "$CONFIG_DB_JSON"
cp "$CONFIG_DB_JSON" "${FAKE_DIR}/vlan-clean.json"
run_config_migration
assert_eq "vlan clean upgrade: exit status" 0 "$RC"
assert_eq "vlan clean upgrade: calls" $'reload -y -n\ndb_migrator.py -o migrate\ndb_migrator.py -o migrate' \
    "$(cat "$CONFIG_CALL_LOG")"
assert_eq "vlan clean upgrade: file unchanged" "" \
    "$(cmp "$CONFIG_DB_JSON" "${FAKE_DIR}/vlan-clean.json" 2>&1)"

# A VLAN migration that changes the config is saved even without a legacy
# mtu to clamp (here: the schema version).
echo '{"VLAN": {"Vlan100": {"vlanid": "100", "mtu": "9100"}},
"VERSIONS": {"DATABASE": {"VERSION": "version_202505_01"}}}' > "$CONFIG_DB_JSON"
run_config_migration
assert_eq "vlan version upgrade: calls" $'reload -y -n\ndb_migrator.py -o migrate\ndb_migrator.py -o migrate' \
    "$(cat "$CONFIG_CALL_LOG")"
assert_eq "vlan version upgrade: saved version" '"version_202605_01"' \
    "$(jq '.VERSIONS.DATABASE.VERSION' "$CONFIG_DB_JSON")"

# If the old file can't be loaded at all, the VLAN migration must not save
# CONFIG_DB over the operator's file.
CONFIG_RELOAD_VALID=never
echo '{"VLAN": {"Vlan100": {"vlanid": "100", "mtu": "9216"}}}' > "$CONFIG_DB_JSON"
cp "$CONFIG_DB_JSON" "${FAKE_DIR}/vlan-unloadable.json"
echo '{}' > "$FAKE_CONFIG_DB"
run_config_migration
assert_eq "vlan failed load: calls" $'reload -y -n\nreload -y -n -f\ndb_migrator.py -o migrate' \
    "$(cat "$CONFIG_CALL_LOG")"
assert_eq "vlan failed load: file unchanged" "" \
    "$(cmp "$CONFIG_DB_JSON" "${FAKE_DIR}/vlan-unloadable.json" 2>&1)"
CONFIG_RELOAD_VALID=file

# A migration that changes the config (here: the schema version) is saved
# even without valid_speeds.
echo '{"PORT": {"Ethernet0": {"speed": "100000"}},
"VERSIONS": {"DATABASE": {"VERSION": "version_202505_01"}}}' > "$CONFIG_DB_JSON"
run_config_migration
assert_eq "version upgrade: calls" $'reload -y -n\ndb_migrator.py -o migrate\ndb_migrator.py -o migrate' \
    "$(cat "$CONFIG_CALL_LOG")"
assert_eq "version upgrade: saved version" '"version_202605_01"' "$(jq '.VERSIONS.DATABASE.VERSION' "$CONFIG_DB_JSON")"

# If the old file can't be loaded at all, CONFIG_DB doesn't hold the
# operator's config, so it must not be saved over the file.
CONFIG_RELOAD_VALID=never
echo '{"PORT": {"Ethernet0": {"valid_speeds": "100000"}}}' > "$CONFIG_DB_JSON"
cp "$CONFIG_DB_JSON" "${FAKE_DIR}/unloadable.json"
echo '{}' > "$FAKE_CONFIG_DB"
run_config_migration
assert_eq "failed load: calls" $'reload -y -n\nreload -y -n -f\ndb_migrator.py -o migrate' "$(cat "$CONFIG_CALL_LOG")"
assert_eq "failed load: file unchanged" "" "$(cmp "$CONFIG_DB_JSON" "${FAKE_DIR}/unloadable.json" 2>&1)"
CONFIG_RELOAD_VALID=file

# A failed export is not a config difference: the file is left alone, no
# temporary file is left behind, and the pending flags make the next boot
# retry the save. A failing sonic-cfggen, output jq can't parse, and a stream
# of multiple JSON objects are all covered.
echo '{"PORT": {"Ethernet0": {"speed": "100000", "valid_speeds": "100000"}}}' > "$CONFIG_DB_JSON"
cp "$CONFIG_DB_JSON" "${FAKE_DIR}/export-fail.json"
for failure in nonzero invalid multiple; do
    CONFIG_EXPORT_FAIL=$failure
    run_config_migration_with_pending_flag
    assert_eq "failed export ($failure): exit status" 1 "$RC"
    assert_eq "failed export ($failure): file unchanged" "" \
        "$(cmp "$CONFIG_DB_JSON" "${FAKE_DIR}/export-fail.json" 2>&1)"
    assert_eq "failed export ($failure): pending flags kept" "present present" \
        "$([ -e "$PENDING_CONFIG_MIGRATION_FLAG" ] && echo present || echo missing) $([ -e "$PENDING_CONFIG_SAVE_FLAG" ] && echo present || echo missing)"
    assert_eq "failed export ($failure): no temporary file left" "" \
        "$(find "$FAKE_DIR" -maxdepth 1 -name '*.tmp.*' -print)"
    set +e; config_db_matches_files; RC=$?; set -e
    assert_eq "failed export ($failure): compare returns error, not a difference" 2 "$RC"
    rm -f "$PENDING_CONFIG_MIGRATION_FLAG" "$PENDING_CONFIG_SAVE_FLAG"
done
CONFIG_EXPORT_FAIL=""

# A current config file that cannot be parsed is a comparison error, not a
# difference: save_migrated_config leaves the file alone.
echo '{"PORT": ' > "$CONFIG_DB_JSON"
cp "$CONFIG_DB_JSON" "${FAKE_DIR}/unparseable.json"
echo '{"PORT": {}}' > "$FAKE_CONFIG_DB"
set +e; save_migrated_config > /dev/null; RC=$?; set -e
assert_eq "unparseable current file: exit status" 1 "$RC"
assert_eq "unparseable current file: file unchanged" "" \
    "$(cmp "$CONFIG_DB_JSON" "${FAKE_DIR}/unparseable.json" 2>&1)"
assert_eq "unparseable current file: no temporary file left" "" \
    "$(find "$FAKE_DIR" -maxdepth 1 -name '*.tmp.*' -print)"
rm -f "$PENDING_CONFIG_MIGRATION_FLAG" "$PENDING_CONFIG_SAVE_FLAG"

# A failed save (the atomic replace cannot be done) also leaves the original
# file in place and keeps the pending flag for the next boot.
echo '{"PORT": {"Ethernet0": {"speed": "100000", "valid_speeds": "100000"}}}' > "$CONFIG_DB_JSON"
cp "$CONFIG_DB_JSON" "${FAKE_DIR}/save-fail.json"
replace_config_db_file() {
    return 1
}
run_config_migration_with_pending_flag
assert_eq "failed save: exit status" 1 "$RC"
assert_eq "failed save: file unchanged" "" "$(cmp "$CONFIG_DB_JSON" "${FAKE_DIR}/save-fail.json" 2>&1)"
assert_eq "failed save: pending flag kept" present \
    "$([ -e "$PENDING_CONFIG_MIGRATION_FLAG" ] && echo present || echo missing)"
assert_eq "failed save: pending save flag kept" present \
    "$([ -e "$PENDING_CONFIG_SAVE_FLAG" ] && echo present || echo missing)"
assert_eq "failed save: no temporary file left" "" \
    "$(find "$FAKE_DIR" -maxdepth 1 -name '*.tmp.*' -print)"
rm -f "$PENDING_CONFIG_MIGRATION_FLAG" "$PENDING_CONFIG_SAVE_FLAG"
replace_config_db_file() {
    local export_file="$1"
    local file="$2"
    chmod "$(stat -c '%a' "$file" 2>/dev/null || echo 644)" "$export_file" 2>/dev/null || true
    mv -f "$export_file" "$file"
}

# Failed save, then the operator saves a newer config before the next boot.
# The retry loads the current config_db.json and must not copy old_config over
# it, which would lose the newer config.
OLD_CONFIG='{"PORT": {"Ethernet0": {"speed": "100000", "valid_speeds": "100000"}},
"VERSIONS": {"DATABASE": {"VERSION": "version_202605_01"}}}'
mkdir -p "$FAKE_OLD_CONFIG"
echo "$OLD_CONFIG" > "${FAKE_OLD_CONFIG}/config_db.json"
rm -f "$CONFIG_DB_JSON" "$PENDING_CONFIG_MIGRATION_FLAG" "$PENDING_CONFIG_SAVE_FLAG"
: > "$CONFIG_COPY_LOG"
echo '{}' > "$FAKE_CONFIG_DB"
replace_config_db_file() {
    return 1
}
run_config_migration_with_pending_flag
assert_eq "retry after failed save: first boot exit status" 1 "$RC"
assert_eq "retry after failed save: first boot copied old config" "config_db.json" \
    "$(cat "$CONFIG_COPY_LOG")"
assert_eq "retry after failed save: pending save set" present \
    "$([ -e "$PENDING_CONFIG_SAVE_FLAG" ] && echo present || echo missing)"

# Between the boots the operator saves the migrated running config.
NEW_CONFIG='{"PORT": {"Ethernet0": {"speed": "40000"}},
"VERSIONS": {"DATABASE": {"VERSION": "version_202605_01"}}}'
echo "$NEW_CONFIG" > "$CONFIG_DB_JSON"
cp "$CONFIG_DB_JSON" "${FAKE_DIR}/newer.json"
echo '{}' > "$FAKE_CONFIG_DB"
run_config_migration
assert_eq "retry after newer save: exit status" 0 "$RC"
assert_eq "retry after newer save: old config copied again" "config_db.json" \
    "$(cat "$CONFIG_COPY_LOG")"
assert_eq "retry after newer save: newer config preserved" "" \
    "$(cmp "$CONFIG_DB_JSON" "${FAKE_DIR}/newer.json" 2>&1)"
assert_eq "retry after newer save: pending flags cleared" "missing missing" \
    "$([ -e "$PENDING_CONFIG_MIGRATION_FLAG" ] && echo present || echo missing) $([ -e "$PENDING_CONFIG_SAVE_FLAG" ] && echo present || echo missing)"
replace_config_db_file() {
    local export_file="$1"
    local file="$2"
    chmod "$(stat -c '%a' "$file" 2>/dev/null || echo 644)" "$export_file" 2>/dev/null || true
    mv -f "$export_file" "$file"
}

# Retry without an intervening save still finishes the save from the current
# (already migrated) config file, again without replaying old_config.
rm -f "$CONFIG_DB_JSON" "$PENDING_CONFIG_MIGRATION_FLAG" "$PENDING_CONFIG_SAVE_FLAG"
: > "$CONFIG_COPY_LOG"
echo '{}' > "$FAKE_CONFIG_DB"
replace_config_db_file() {
    return 1
}
run_config_migration_with_pending_flag
assert_eq "retry from migrated file: first boot exit status" 1 "$RC"
replace_config_db_file() {
    local export_file="$1"
    local file="$2"
    chmod "$(stat -c '%a' "$file" 2>/dev/null || echo 644)" "$export_file" 2>/dev/null || true
    mv -f "$export_file" "$file"
}
echo '{}' > "$FAKE_CONFIG_DB"
run_config_migration
assert_eq "retry from migrated file: exit status" 0 "$RC"
assert_eq "retry from migrated file: old config copied again" "config_db.json" \
    "$(cat "$CONFIG_COPY_LOG")"
assert_eq "retry from migrated file: field left in saved file" false \
    "$(jq '[.PORT[] | has("valid_speeds")] | any' "$CONFIG_DB_JSON")"
assert_eq "retry from migrated file: pending flags cleared" "missing missing" \
    "$([ -e "$PENDING_CONFIG_MIGRATION_FLAG" ] && echo present || echo missing) $([ -e "$PENDING_CONFIG_SAVE_FLAG" ] && echo present || echo missing)"


# Marker-failure regression: if the save marker cannot be created, the
# old-image copy path must not stay armed. Otherwise a later boot could copy
# old_config over a config the operator saved after the failed attempt.
mkdir -p "$FAKE_OLD_CONFIG"
echo "$OLD_CONFIG" > "${FAKE_OLD_CONFIG}/config_db.json"
rm -f "$CONFIG_DB_JSON" "$PENDING_CONFIG_MIGRATION_FLAG" "$PENDING_CONFIG_SAVE_FLAG"
: > "$CONFIG_COPY_LOG"
echo '{}' > "$FAKE_CONFIG_DB"
MARKER_TRANSITION_FAIL=true
run_config_migration_with_pending_flag
assert_eq "marker failure: exit status" 1 "$RC"
assert_eq "marker failure: migration flag disarmed" missing \
    "$([ -e "$PENDING_CONFIG_MIGRATION_FLAG" ] && echo present || echo missing)"
assert_eq "marker failure: save flag not created" missing \
    "$([ -e "$PENDING_CONFIG_SAVE_FLAG" ] && echo present || echo missing)"
assert_eq "marker failure: first boot copied old config" "config_db.json" \
    "$(cat "$CONFIG_COPY_LOG")"
MARKER_TRANSITION_FAIL=false

# The operator saves a newer config after the failure. With the old copy path
# disarmed, the next boot does not replay old_config over it.
NEW_CONFIG='{"PORT": {"Ethernet0": {"speed": "40000"}},
"VERSIONS": {"DATABASE": {"VERSION": "version_202605_01"}}}'
echo "$NEW_CONFIG" > "$CONFIG_DB_JSON"
cp "$CONFIG_DB_JSON" "${FAKE_DIR}/marker-newer.json"
run_boot_migration_if_pending
assert_eq "marker failure: later boot copied old config again" "config_db.json" \
    "$(cat "$CONFIG_COPY_LOG")"
assert_eq "marker failure: newer config preserved" "" \
    "$(cmp "$CONFIG_DB_JSON" "${FAKE_DIR}/marker-newer.json" 2>&1)"

# Multi-ASIC: a difference in one ASIC namespace alone counts.
NUM_ASIC=2
echo '{"PORT": {}}' > "$CONFIG_DB_JSON"
echo '{"PORT": {}}' > "$FAKE_CONFIG_DB"
for ns in 0 1; do
    echo '{"PORT": {"Ethernet0": {"speed": "100000"}}}' > "${FAKE_DIR}/config_db${ns}.json"
    cp "${FAKE_DIR}/config_db${ns}.json" "${FAKE_DIR}/configdb_asic${ns}.json"
done
set +e; config_db_matches_files; RC=$?; set -e
assert_eq "multi-asic, all equal: matches" 0 "$RC"
echo '{"PORT": {"Ethernet0": {"speed": "100000", "valid_speeds": "100000"}}}' > "${FAKE_DIR}/config_db1.json"
set +e; config_db_matches_files; RC=$?; set -e
assert_eq "multi-asic, asic1 differs: matches" 1 "$RC"
# The same comparison catches a legacy VLAN mtu in one ASIC namespace.
echo '{"VLAN": {"Vlan100": {"vlanid": "100", "mtu": "9100"}}}' > "$CONFIG_DB_JSON"
echo '{"VLAN": {"Vlan100": {"vlanid": "100", "mtu": "9100"}}}' > "$FAKE_CONFIG_DB"
for ns in 0 1; do
    echo '{"VLAN": {"Vlan100": {"vlanid": "100", "mtu": "9100"}}}' > "${FAKE_DIR}/config_db${ns}.json"
    cp "${FAKE_DIR}/config_db${ns}.json" "${FAKE_DIR}/configdb_asic${ns}.json"
done
set +e; config_db_matches_files; RC=$?; set -e
assert_eq "multi-asic vlan, all equal: matches" 0 "$RC"
echo '{"VLAN": {"Vlan100": {"vlanid": "100", "mtu": "9216"}}}' > "${FAKE_DIR}/config_db1.json"
set +e; config_db_matches_files; RC=$?; set -e
assert_eq "multi-asic vlan, asic1 differs: matches" 1 "$RC"
NUM_ASIC=1

# Warm reboot into a new image: CONFIG_DB comes from the redis dump, not from
# the file, so it is migrated but neither reloaded nor saved.
rm -rf "$FAKE_OLD_CONFIG"
rm -f "$PENDING_CONFIG_MIGRATION_FLAG" "$PENDING_CONFIG_SAVE_FLAG"
WARM_BOOT=true
echo '{"PORT": {"Ethernet0": {"valid_speeds": "100000"}}}' > "$CONFIG_DB_JSON"
echo '{"PORT": {"Ethernet0": {"valid_speeds": "100000"}}}' > "$FAKE_CONFIG_DB"
load_cold_booted_namespaces() {
    :
}
run_config_migration
assert_eq "warm upgrade: exit status" 0 "$RC"
assert_eq "warm upgrade: calls" "db_migrator.py -o migrate" "$(cat "$CONFIG_CALL_LOG")"
assert_eq "warm upgrade: no save pending" missing \
    "$([ -e "$PENDING_CONFIG_SAVE_FLAG" ] && echo present || echo missing)"
WARM_BOOT=false

# Warm upgrade with a legacy VLAN mtu of 9216 in the saved file. CONFIG_DB is
# migrated but not saved (it came from the redis dump), so keep the save
# retry: the next cold boot migrates the file with the shared save path. Until
# then a reload of that file is explicitly not expected; a cold boot is needed.
rm -rf "$FAKE_OLD_CONFIG"
rm -f "$PENDING_CONFIG_MIGRATION_FLAG" "$PENDING_CONFIG_SAVE_FLAG"
WARM_BOOT=true
echo '{"VLAN": {"Vlan100": {"vlanid": "100", "mtu": "9216"}},
"VERSIONS": {"DATABASE": {"VERSION": "version_202605_01"}}}' > "$CONFIG_DB_JSON"
cp "$CONFIG_DB_JSON" "${FAKE_DIR}/warm-vlan.json"
echo '{"VLAN": {"Vlan100": {"vlanid": "100", "mtu": "9216"}},
"VERSIONS": {"DATABASE": {"VERSION": "version_202605_01"}}}' > "$FAKE_CONFIG_DB"
run_config_migration_with_pending_flag
assert_eq "warm vlan upgrade: exit status" 0 "$RC"
assert_eq "warm vlan upgrade: calls" "db_migrator.py -o migrate" "$(cat "$CONFIG_CALL_LOG")"
assert_eq "warm vlan upgrade: file unchanged until cold boot" "" \
    "$(cmp "$CONFIG_DB_JSON" "${FAKE_DIR}/warm-vlan.json" 2>&1)"
assert_eq "warm vlan upgrade: save retry kept" present \
    "$([ -e "$PENDING_CONFIG_SAVE_FLAG" ] && echo present || echo missing)"
assert_eq "warm vlan upgrade: migration flag cleared" missing \
    "$([ -e "$PENDING_CONFIG_MIGRATION_FLAG" ] && echo present || echo missing)"
WARM_BOOT=false

# The next cold boot retries the save from the current file, clamps the VLAN
# mtu, and clears both pending flags.
CONFIG_RELOAD_VALID=file
run_config_migration
assert_eq "warm vlan upgrade: cold retry exit status" 0 "$RC"
assert_eq "warm vlan upgrade: mtu after cold retry" '"9100"' \
    "$(jq '.VLAN.Vlan100.mtu' "$CONFIG_DB_JSON")"
assert_eq "warm vlan upgrade: pending flags after cold retry" "missing missing" \
    "$([ -e "$PENDING_CONFIG_MIGRATION_FLAG" ] && echo present || echo missing) $([ -e "$PENDING_CONFIG_SAVE_FLAG" ] && echo present || echo missing)"

echo "PASS: config-setup tests"
