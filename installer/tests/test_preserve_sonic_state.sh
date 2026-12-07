#!/bin/sh
# Standalone test for installer/preserve_sonic_state.sh.
set -eu

here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
. "$here/../preserve_sonic_state.sh"

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

source_root="$tmp/running"
target_rw="$tmp/image/rw"
mkdir -p "$source_root/etc/ssh" "$source_root/etc/network/interfaces.d"

printf 'test-private-key\n' > "$source_root/etc/ssh/ssh_host_ed25519_key"
chmod 600 "$source_root/etc/ssh/ssh_host_ed25519_key"
printf 'ssh-ed25519 AAAATEST\n' > "$source_root/etc/ssh/ssh_host_ed25519_key.pub"
chmod 644 "$source_root/etc/ssh/ssh_host_ed25519_key.pub"
printf 'hwaddress ether 02:00:00:00:00:01\n' > "$source_root/etc/network/interfaces.d/eth0-mac"
chmod 644 "$source_root/etc/network/interfaces.d/eth0-mac"

# An extra key from the freshly installed image must not survive; otherwise
# known_hosts could learn a second fingerprint for the same host.
mkdir -p "$target_rw/etc/ssh"
printf 'stale\n' > "$target_rw/etc/ssh/ssh_host_rsa_key"

preserve_sonic_state "$target_rw" "$source_root"

for name in ssh_host_ed25519_key ssh_host_ed25519_key.pub; do
    cmp "$source_root/etc/ssh/$name" "$target_rw/etc/ssh/$name"
done
cmp "$source_root/etc/network/interfaces.d/eth0-mac" \
    "$target_rw/etc/network/interfaces.d/eth0-mac"

[ ! -e "$target_rw/etc/ssh/ssh_host_rsa_key" ]

[ "$(stat -c %a "$target_rw/etc/ssh/ssh_host_ed25519_key")" = 600 ]
[ "$(stat -c %a "$target_rw/etc/ssh/ssh_host_ed25519_key.pub")" = 644 ]
[ "$(stat -c %a "$target_rw/etc/network/interfaces.d/eth0-mac")" = 644 ]

# With no state in the source root nothing is created, but a stale target
# MAC override is removed.
empty_source="$tmp/empty"
mkdir -p "$empty_source"
stale_mac_dir="$tmp/stale-image/rw/etc/network/interfaces.d"
mkdir -p "$stale_mac_dir"
printf 'hwaddress ether 02:00:00:00:00:99\n' > "$stale_mac_dir/eth0-mac"
preserve_sonic_state "$tmp/stale-image/rw" "$empty_source"
[ ! -e "$stale_mac_dir/eth0-mac" ]
preserve_sonic_state "$tmp/empty-image/rw" "$empty_source"
[ ! -e "$tmp/empty-image/rw" ]

echo "PASS!!"
