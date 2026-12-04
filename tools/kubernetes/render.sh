#!/usr/bin/env bash
set -euo pipefail

# Render a Kubernetes manifest template with generic, overridable defaults.
# Environment variables (defaults):
#   SONIC_BUILD_NAMESPACE       sonic-build
#   SONIC_BUILD_PVC             sonic-work
#   SONIC_BUILD_STORAGE_CLASS   unset (cluster default StorageClass)
#   SONIC_BUILD_NODE            unset (no hostname selector)
#   SONIC_BUILD_WORKSPACE_GIB   builder.yaml: 300; ephemeral/preflight: 150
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

# The persistent builder default leaves headroom above the 150 GiB that
# check-storage.sh requires to remain after the checkout and Docker layers.
default_budget=150
case ${template##*/} in
    builder.yaml) default_budget=300 ;;
esac
budget=${SONIC_BUILD_WORKSPACE_GIB:-$default_budget}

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

# Escape a value for insertion inside a YAML double-quoted scalar.
escape_yaml() {
    local value=$1
    value=${value//\\/\\\\}
    value=${value//\"/\\\"}
    printf '%s' "$value"
}

include_node=0
[[ -n $node ]] && include_node=1
include_storage=0
[[ -n $storage_class ]] && include_storage=1

namespace=$(escape_sed "$(escape_yaml "$namespace")")
pvc=$(escape_sed "$(escape_yaml "$pvc")")
storage_class=$(escape_sed "$(escape_yaml "$storage_class")")
node=$(escape_sed "$(escape_yaml "$node")")

render() {
    awk -v include_node="$include_node" -v include_storage="$include_storage" '
        /^    # BEGIN NODE HOSTNAME$/ { in_node=1; next }
        /^    # END NODE HOSTNAME$/ { in_node=0; next }
        /^  # BEGIN STORAGE CLASS$/ { in_storage=1; next }
        /^  # END STORAGE CLASS$/ { in_storage=0; next }
        in_node && !include_node { next }
        in_storage && !include_storage { next }
        { print }
    ' "$template" |
    sed \
        -e "s|\${SONIC_BUILD_NAMESPACE}|$namespace|g" \
        -e "s|\${SONIC_BUILD_PVC}|$pvc|g" \
        -e "s|\${SONIC_BUILD_STORAGE_CLASS}|$storage_class|g" \
        -e "s|\${SONIC_BUILD_NODE}|$node|g" \
        -e "s|\${SONIC_BUILD_WORKSPACE_GIB}|$(escape_sed "$budget")|g"
}

if [[ -n $output ]]; then
    render > "$output"
else
    render
fi
