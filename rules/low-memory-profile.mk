# Opt-in low-memory build profile: ENABLE_LOW_MEMORY_PROFILE=y in rules/config,
# rules/config.user or on the make command line.
#
# Builds an image without the containers and host services that the default
# L2/L3, LLDP, LACP, BGP, gNMI, sFlow and platform (optics/CMIS) workflows do
# not use. It is meant for memory-constrained virtual test deployments, where
# every container image also occupies guest RAM (a full-image guest can extract
# the whole docker filesystem into a RAM-backed /var/lib/docker), and where the
# feature set above is what the test cases exercise.
#
# The default image is unchanged: this file assigns nothing unless the profile
# is enabled. Nothing here disables gNMI (docker-sonic-gnmi), sFlow
# (docker-sflow), LLDP, teamd/LACP, BGP/FRR, swss, syncd, database, pmon or the
# platform containers.
#
# What the profile does not support: the gNOI system RPCs System.Reboot,
# System.CancelReboot (both mutating) and System.RebootStatus (read-only). gnmi
# still accepts all three, but nothing answers: the subscriber behind those
# channels is rebootbackend in docker-sysmgr, which this profile does not install
# (INCLUDE_SYSMGR = n). Other gNMI Get/Subscribe reads are unaffected. The gearbox
# images (gbsyncd) are dropped for every platform, so the profile is not
# suitable for gearbox platforms.
ifeq ($(ENABLE_LOW_MEMORY_PROFILE),y)

# sysmgr/rebootbackend: the gNOI system RPCs above go unanswered without it.
INCLUDE_SYSMGR = n

# SNMP agent and its MIB processing: not used by the default workflows.
INCLUDE_SNMP = n

# REST/CLI management framework server. The SONiC CLI itself is in the base
# image and is not affected.
INCLUDE_MGMT_FRAMEWORK = n

# IPv6 router advertisements.
INCLUDE_ROUTER_ADVERTISER = n

# System event collection daemon.
INCLUDE_SYSTEM_EVENTD = n

# Gearbox syncds (gbsyncd): the image ships one per gearbox platform; none is
# used unless the platform has gearboxes.
INCLUDE_GBSYNCD = n

# MACsec, P4RT, mux (dual-ToR), DASH HA and high-frequency telemetry (OTEL)
# containers: protocol/feature support that the default workflows do not enable.
INCLUDE_MACSEC = n
INCLUDE_P4RT = n
INCLUDE_MUX = n
INCLUDE_DASH_HA = n
INCLUDE_SYSTEM_OTEL = n
INCLUDE_SYSTEM_BMP = n

# Event-driven techsupport collection.
ENABLE_AUTO_TECH_SUPPORT = n

endif
