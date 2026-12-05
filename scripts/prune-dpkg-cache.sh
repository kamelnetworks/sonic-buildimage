#!/bin/bash
# Bound the persistent rwcache artifact cache.
#
# SONIC_DPKG_CACHE_SOURCE (usually /var/cache/sonic/artifacts) lives on a PVC
# shared by several runners. A full filesystem used to leave truncated .tgz
# entries behind, which later builds failed to load. Delete entries older than
# MAX_AGE_DAYS, then, if the filesystem was above HIGH_PCT full, delete the
# least-recently-modified *.tgz entries until it is below LOW_PCT.
#
# The prune is serialized with flock() on a lockfile in the cache directory so
# concurrent runners cannot delete the same entries at once. Entries are only
# ever removed, never rewritten; cache writers use an atomic temp-name + mv.
#
# This script never fails the calling job: errors are warnings and it exits 0.
#
# Usage: scripts/prune-dpkg-cache.sh [CACHE_DIR]
#   CACHE_DIR defaults to $SONIC_DPKG_CACHE_SOURCE. It may be the PVC root or
#   the mounted artifacts directory (a child named artifacts/ is detected).

set -u

CACHE_DIR=${1:-${SONIC_DPKG_CACHE_SOURCE:-}}
HIGH_PCT=${CACHE_PRUNE_HIGH_PCT:-75}
LOW_PCT=${CACHE_PRUNE_LOW_PCT:-60}
MAX_AGE_DAYS=${CACHE_PRUNE_MAX_AGE_DAYS:-14}
LOCK_WAIT=${CACHE_PRUNE_LOCK_WAIT:-60}

log() { echo "[cache-prune] $*"; }
warn() { echo "::warning::[cache-prune] $*"; }

if [[ -z "$CACHE_DIR" ]]; then
    warn "cache directory is not set; skipping prune"
    exit 0
fi
if [[ ! -d "$CACHE_DIR" ]]; then
    warn "cache directory $CACHE_DIR does not exist; skipping prune"
    exit 0
fi

# Accept either the PVC root or the SONIC_DPKG_CACHE_SOURCE directory itself.
ARTIFACTS_DIR=$CACHE_DIR
if [[ -d "$CACHE_DIR/artifacts" ]]; then
    ARTIFACTS_DIR="$CACHE_DIR/artifacts"
fi
LOCKFILE="$CACHE_DIR/.prune.lock"

usage_pct() {
    df -Pk "$CACHE_DIR" 2>/dev/null | awk 'NR==2 && $2 > 0 { printf "%.1f", $3 * 100 / $2 }'
}

artifact_stats() {
    local count bytes
    count=$(find "$ARTIFACTS_DIR" -maxdepth 1 -type f -name '*.tgz' 2>/dev/null | wc -l)
    bytes=$(find "$ARTIFACTS_DIR" -maxdepth 1 -type f -name '*.tgz' -printf '%s\n' 2>/dev/null \
        | awk '{s += $1} END {print s + 0}')
    echo "$count $bytes"
}

if ! command -v flock >/dev/null 2>&1; then
    warn "flock is not available; refusing to prune without the cache lock"
    exit 0
fi
exec 9>"$LOCKFILE" || {
    warn "cannot open lockfile $LOCKFILE; skipping prune"
    exit 0
}
if ! flock -x -w "$LOCK_WAIT" 9; then
    warn "another prune holds $LOCKFILE; skipping this run"
    exit 0
fi

read -r before_count before_bytes <<< "$(artifact_stats)"
before_pct=$(usage_pct)
if [[ -z "$before_pct" ]]; then
    warn "cannot determine usage of $CACHE_DIR; skipping prune"
    exit 0
fi
log "before: ${before_pct}% used, ${before_count} entries, ${before_bytes} bytes in $ARTIFACTS_DIR"

old_deleted=0
while IFS= read -r -d '' path; do
    if rm -f -- "$path"; then
        old_deleted=$((old_deleted + 1))
    fi
done < <(find "$ARTIFACTS_DIR" -maxdepth 1 -type f -name '*.tgz' \
    -mtime +"$MAX_AGE_DAYS" -print0 2>/dev/null)
log "removed ${old_deleted} entries older than ${MAX_AGE_DAYS} days"

trimmed=0
if awk -v u="$before_pct" -v h="$HIGH_PCT" 'BEGIN { exit !(u > h) }'; then
    current_pct=$(usage_pct)
    while [[ -n "$current_pct" ]] && \
        awk -v u="$current_pct" -v l="$LOW_PCT" 'BEGIN { exit !(u >= l) }'; do
        oldest=$(find "$ARTIFACTS_DIR" -maxdepth 1 -type f -name '*.tgz' \
            -printf '%T@ %p\n' 2>/dev/null | sort -n | head -n 1 | cut -d' ' -f2-)
        if [[ -z "$oldest" ]]; then
            warn "usage is still ${current_pct}% but there are no entries left to prune"
            break
        fi
        if ! rm -f -- "$oldest"; then
            warn "failed to remove $oldest; stopping prune"
            break
        fi
        trimmed=$((trimmed + 1))
        current_pct=$(usage_pct)
    done
    log "removed ${trimmed} least-recently-modified entries to get below ${LOW_PCT}%"
fi

read -r after_count after_bytes <<< "$(artifact_stats)"
after_pct=$(usage_pct)
log "after: ${after_pct:-unknown}% used, ${after_count} entries, ${after_bytes} bytes in $ARTIFACTS_DIR"

exit 0
