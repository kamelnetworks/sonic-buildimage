#!/bin/bash
set -euo pipefail

source_dir=$(cd "$(dirname "$0")/.." && pwd)
test_dir=$(mktemp -d)
trap 'rm -rf "$test_dir"' EXIT
cd "$test_dir"
mkdir net
sed "s@/sys/class/net@$test_dir/net@" "$source_dir/wait-warm-boot-ports" > wait-for-ports

cat > mock-functions <<'MOCK'
sonic-db-cli() {
    case "$1/$2/$3/$4" in
        'CONFIG_DB/HGET/DEVICE_METADATA|localhost/platform') echo "$TEST_PLATFORM" ;;
        'CONFIG_DB/KEYS/PORT|*/') printf 'PORT|Ethernet0\nPORT|Ethernet4\n' ;;
        APPL_DB/HGET/PORT_TABLE:PortInitDone/lanes)
            [[ ! -e marker ]] || echo 0
            ;;
        *) echo "Unexpected DB command: $*" >&2; return 1 ;;
    esac
}
sleep() {
    printf '%s\n' "$1" >> sleeps
    case "$TEST_CASE" in
        stale-marker) touch net/Ethernet4 ;;
        missing-marker) touch marker ;;
        timeout) SECONDS=55 ;;
        *) exit 2 ;;
    esac
}
MOCK

export BASH_ENV="$test_dir/mock-functions"
export TEST_PLATFORM=x86_64-cel_questone_2-r0

# A restored marker cannot release the gate while even one device is absent.
touch marker net/Ethernet0
TEST_CASE=stale-marker bash wait-for-ports > output
[[ "$(cat sleeps)" == '0.5' ]]
grep -q 'ports available' output

# Live ports alone do not release the gate without PortInitDone.
rm marker sleeps
TEST_CASE=missing-marker bash wait-for-ports > output
[[ "$(cat sleeps)" == '0.5' ]]
grep -q 'ports available' output

# Missing ports release the management units at the deadline.
rm net/Ethernet4 sleeps
TEST_CASE=timeout bash wait-for-ports > output 2>&1
grep -q 'Timed out waiting' output

# Platforms outside the pilot skip the polling loop.
rm sleeps
TEST_PLATFORM=other TEST_CASE=unsupported bash wait-for-ports
[[ ! -e sleeps ]]

# Systemd skips cold boots and has both execution and queued-job limits.
grep -Fxq 'ConditionKernelCommandLine=SONIC_BOOT_TYPE=warm' "$source_dir/warm-boot-ports.service"
grep -Fxq 'JobTimeoutSec=65s' "$source_dir/warm-boot-ports.service"
grep -Fxq 'TimeoutStartSec=60s' "$source_dir/warm-boot-ports.service"
grep -Fxq 'Wants=warm-boot-ports.service' "$source_dir/after-warm-boot-ports.conf"
grep -Fxq 'After=warm-boot-ports.service' "$source_dir/after-warm-boot-ports.conf"
extension="$source_dir/../../build_templates/sonic_debian_extension.j2"
grep -Fq '/logrotate-config.service.d/after-warm-boot-ports.conf' "$extension"
grep -Fxq 'After=logrotate-config.service' "$source_dir/../logrotate/logrotateOverride.conf"

echo "Warm boot port gate tests passed"
