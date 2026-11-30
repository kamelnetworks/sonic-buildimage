#!/usr/bin/env bash
set -euo pipefail

# Render a Kubernetes manifest template with generic, overridable defaults.
# Environment variables (defaults):
#   SONIC_BUILD_NAMESPACE       sonic-build
#   SONIC_BUILD_PVC             sonic-work
#   SONIC_BUILD_STORAGE_CLASS   unset (cluster default StorageClass)
#   SONIC_BUILD_NODE            unset (no nodeSelector)
#   SONIC_BUILD_WORKSPACE_GIB   150
if (( $# < 1 || $# > 2 )); then
    echo "Usage: $0 <manifest.yaml> [output.yaml]" >&2
    exit 2
fi

template=$1
output=${2:-}
namespace=${SONIC_BUILD_NAMESPACE:-sonic-build}
pvc=${SONIC_BUILD_PVC:-sonic-work}
storage_class=${SONIC_BUILD_STORAGE_CLASS:-}
node=${SONIC_BUILD_NODE:-}
budget=${SONIC_BUILD_WORKSPACE_GIB:-150}

if [[ ! -r $template ]]; then
    echo "Cannot read manifest template: $template" >&2
    exit 2
fi
if [[ ! $budget =~ ^[1-9][0-9]{0,6}$ ]]; then
    echo 'SONIC_BUILD_WORKSPACE_GIB must be a positive integer (GiB).' >&2
    exit 2
fi

escape_sed() {
    printf '%s' "$1" | sed 's/[\\&|]/\\&/g'
}

include_node=0
[[ -n $node ]] && include_node=1
include_storage=0
[[ -n $storage_class ]] && include_storage=1

render() {
    awk -v include_node="$include_node" -v include_storage="$include_storage" '
        /^  # BEGIN NODE SELECTOR$/ { in_node=1; next }
        /^  # END NODE SELECTOR$/ { in_node=0; next }
        /^  # BEGIN STORAGE CLASS$/ { in_storage=1; next }
        /^  # END STORAGE CLASS$/ { in_storage=0; next }
        in_node && !include_node { next }
        in_storage && !include_storage { next }
        { print }
    ' "$template" |
    sed \
        -e "s|\${SONIC_BUILD_NAMESPACE}|$(escape_sed "$namespace")|g" \
        -e "s|\${SONIC_BUILD_PVC}|$(escape_sed "$pvc")|g" \
        -e "s|\${SONIC_BUILD_STORAGE_CLASS}|$(escape_sed "$storage_class")|g" \
        -e "s|\${SONIC_BUILD_NODE}|$(escape_sed "$node")|g" \
        -e "s|\${SONIC_BUILD_WORKSPACE_GIB}|$(escape_sed "$budget")|g"
}

if [[ -n $output ]]; then
    render > "$output"
else
    render
fi
