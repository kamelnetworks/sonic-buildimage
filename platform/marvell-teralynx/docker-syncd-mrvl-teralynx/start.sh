#!/usr/bin/env bash

# The SAI binds its drop monitor netlink socket to syncd's PID. Containers
# share the host's network namespace but have their own PIDs, so another
# container's process with the same PID (zebra, in practice) can already hold
# that address. Start syncd at a PID that the other containers don't reach.
echo 20000 > /proc/sys/kernel/ns_last_pid

if [ -f /usr/bin/ivm_start.sh ];
then
   /usr/bin/ivm_start.sh
fi
