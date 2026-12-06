#!/bin/bash
# Bound the persistent rwcache artifact cache.
#
# SONIC_DPKG_CACHE_SOURCE (usually /var/cache/sonic/artifacts) lives on a PVC
# shared by several runners. A full filesystem used to leave truncated .tgz
# entries behind, which later builds failed to load. Delete entries older than
# MAX_AGE_DAYS, then, if the filesystem was above HIGH_PCT full, delete the
# least-recently-modified *.tgz entries until the bytes freed reaches the
# amount needed to get below LOW_PCT.
#
# The trim target is computed from one df sample and the entries are listed
# once, oldest first. A filesystem whose usage lags after unlink (CephFS, open
# deleted files, other data on the same filesystem) therefore cannot make the
# loop delete the whole cache. Entries newer than MIN_AGE_HOURS are never
# trimmed.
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
MIN_AGE_HOURS=${CACHE_PRUNE_MIN_AGE_HOURS:-6}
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

# Percentage here is used/total, not df's used/(used+avail) Use%: the
# thresholds below are expressed as a fraction of the filesystem size. On
# filesystems with reserved blocks this reads slightly lower than df.
df_stats() {
    df -Pk "$CACHE_DIR" 2>/dev/null | awk '
        NR == 2 && $2 > 0 { printf "%.1f %d %d %d", $3 * 100 / $2, $2, $3, $4 }
    '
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
read -r before_pct size_kb used_kb avail_kb <<< "$(df_stats)"
if [[ -z "${before_pct:-}" ]]; then
    warn "cannot determine usage of $CACHE_DIR; skipping prune"
    exit 0
fi
log "before: ${before_pct}% used, ${before_count} entries, ${before_bytes} bytes in $ARTIFACTS_DIR"

# Incomplete saves are hidden temp names, never *.tgz. Remove ones whose writer
# was killed (SIGKILL/pod eviction) more than six hours ago.
stale_tmp=0
while IFS= read -r -d '' path; do
    if rm -f -- "$path"; then
        stale_tmp=$((stale_tmp + 1))
    fi
done < <(find "$ARTIFACTS_DIR" -maxdepth 1 -type f -name '.*.tgz.*.tmp' \
    -mmin +360 -print0 2>/dev/null)
log "removed ${stale_tmp} stale temporary archives"

# Compute the amount to free once from the before-prune df sample. This bounds
# the trim even when df keeps reporting the old usage after the unlinks.
target_bytes=0
if awk -v u="$before_pct" -v h="$HIGH_PCT" 'BEGIN { exit !(u > h) }'; then
    target_bytes=$(awk -v used="$used_kb" -v size="$size_kb" -v low="$LOW_PCT" '
        BEGIN {
            target = used * 1024 - size * 1024 * low / 100
            if (target < 0) target = 0
            printf "%.0f", target
        }
    ')
    log "usage is above ${HIGH_PCT}%; need to free ${target_bytes} bytes to reach ${LOW_PCT}%"
fi

now=$(date +%s)
max_age_secs=$((MAX_AGE_DAYS * 86400))
min_age_secs=$((MIN_AGE_HOURS * 3600))
old_deleted=0
trimmed=0
freed=0

# One listing, oldest first: old entries are always removed; if a trim is
# needed, continue into the eligible (> MIN_AGE_HOURS) entries until the byte
# target is reached. Everything after the first kept entry is newer, so stop.
while IFS=' ' read -r size mtime path; do
    [[ -n "${path:-}" ]] || continue
    mtime_int=${mtime%%.*}
    age=$((now - mtime_int))
    if (( age > max_age_secs )); then
        if rm -f -- "$path"; then
            old_deleted=$((old_deleted + 1))
            freed=$((freed + size))
        fi
    elif (( target_bytes > 0 && freed < target_bytes && age > min_age_secs )); then
        if rm -f -- "$path"; then
            trimmed=$((trimmed + 1))
            freed=$((freed + size))
        else
            warn "failed to remove $path; stopping trim"
            break
        fi
    else
        break
    fi
done < <(find "$ARTIFACTS_DIR" -maxdepth 1 -type f -name '*.tgz' \
    -printf '%s %T@ %p\n' 2>/dev/null | sort -k2,2n)

log "removed ${old_deleted} entries older than ${MAX_AGE_DAYS} days"
if (( target_bytes > 0 )); then
    log "trimmed ${trimmed} entries older than ${MIN_AGE_HOURS} hours, freed ${freed} bytes total"
fi

read -r after_count after_bytes <<< "$(artifact_stats)"
read -r after_pct after_size_kb after_used_kb after_avail_kb <<< "$(df_stats)"
log "after: ${after_pct:-unknown}% used, ${after_count} entries, ${after_bytes} bytes in $ARTIFACTS_DIR"

exit 0
