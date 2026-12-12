# Default low-memory build profile for the release image. Set
# ENABLE_LOW_MEMORY_PROFILE=n in rules/config.user or on the make command line
# to build the full image, including SNMP and gearbox syncds.
#
# The profile keeps gNMI, gNOI (including rebootbackend in sysmgr), sFlow,
# LLDP, LACP, BGP/FRR, swss, syncd, database, pmon and platform containers.
# Virtual deployments with RAM-backed Docker storage also save guest memory
# because the boot process extracts fewer container images into the tmpfs.
ifeq ($(ENABLE_LOW_MEMORY_PROFILE),y)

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
