#!/bin/sh
#
# Copy state that config-setup does not migrate into the overlay upperdir of
# the image currently being installed. This runs from the installer embedded
# in the *new* image, so it works when the running image predates this helper.
#
# Usage: preserve_sonic_state <target-image-dir>/rw [source-root]
#
# The SSH host key files are security-sensitive: never print their contents.

preserve_sonic_state()
{
    target_rw="$1"
    source_root="${2:-/}"

    if [ -z "$target_rw" ]; then
        echo "preserve_sonic_state: missing target overlay directory" >&2
        return 1
    fi

    copied=0

    source_ssh="$source_root/etc/ssh"
    if [ -d "$source_ssh" ]; then
        have_keys=0
        for key in "$source_ssh"/ssh_host_*; do
            [ -e "$key" ] || continue
            have_keys=1
            break
        done

        if [ "$have_keys" -eq 1 ]; then
            echo "Preserving SSH host keys in the new image"
            mkdir -p "$target_rw/etc/ssh" || return 1
            rm -f "$target_rw"/etc/ssh/ssh_host_* || return 1
            for key in "$source_ssh"/ssh_host_*; do
                [ -e "$key" ] || continue
                cp -p "$key" "$target_rw/etc/ssh/" || return 1
                copied=$((copied + 1))
            done
        fi
    fi

    source_mgmt_mac="$source_root/etc/network/interfaces.d/eth0-mac"
    target_mgmt_mac="$target_rw/etc/network/interfaces.d/eth0-mac"
    if [ -f "$source_mgmt_mac" ]; then
        echo "Preserving the management MAC override in the new image"
        mkdir -p "$target_rw/etc/network/interfaces.d" || return 1
        cp -p "$source_mgmt_mac" "$target_mgmt_mac" || return 1
        copied=$((copied + 1))
    elif [ -f "$target_mgmt_mac" ]; then
        # The operator removed the override on the running image; do not
        # resurrect it from a stale target overlay.
        rm -f "$target_mgmt_mac" || return 1
    fi

    if [ "$copied" -eq 0 ]; then
        echo "No SSH host keys or management MAC override found to preserve"
    fi

    return 0
}
