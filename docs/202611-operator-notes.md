# 202611 operator notes

See the [Trident 3 EVPN notes](202611-td3-evpn.md) for tunnel capacity and remote ARP behavior.

## FEC after a breakout round trip through 10G

Breaking out a 100G/50G port with RS-FEC to `4x10G` gives the 10G children
`fec none`; that is correct. Breaking the children back up to 100G/50G then
inherits `none` from them, following the #200/#226 rule that a new port
inherits the old active FEC. Against a peer expecting RS, the link stays down.

After any round trip through a 10G breakout mode, restore FEC explicitly:

```sh
config interface fec <port> rs
```

Evidence: [#47 comment 7348676647](https://github.com/kamelnetworks/sonic-buildimage/issues/47#issuecomment-7348676647).

## VLAN_ID matches can differ on untagged ingress

The SONiC ACL `VLAN_ID` qualifier programs SAI `OUTER_VLAN_ID`. A rule can be
`Active` even when it does not match untagged traffic entering an access port.
In the lab, Silverstone-X (Teralynx 7) matched frames tagged with VLAN 920 and
let untagged frames classified into that same VLAN pass. The tested
Trident 3 switches matched the untagged access traffic.

For an untagged member port, bind the ingress ACL table to the intended port
or LAG. If a port has multiple VLANs, test tagged and untagged traffic
separately before relying on a VLAN match. Verify both the rule counters and
what reaches the receiver.

See the [hardware results](https://github.com/kamelnetworks/sonic-buildimage/issues/47#issuecomment-7519633857)
and [#295](https://github.com/kamelnetworks/sonic-buildimage/issues/295).

## Control-plane ACLs need allow tables for management services

`caclmgrd` adds a final default DROP to both the IPv4 and IPv6 INPUT chains as
soon as it translates at least one `CTRLPLANE` ACL rule. A BGP-only table is
enough to cut SSH, SNMP and metrics. Always add allow tables for every
management service that must remain reachable, not just BGP. This is upstream
`caclmgrd` behaviour (`num_ctrl_plane_acl_rules`).

Before applying a control-plane ACL, check the complete IPv4 and IPv6 rule
sets against every required management path. For a proxy or jump host, use
the client address as seen by the switch. Keep a working console available
for rollback, especially if deployment writes the rules in stages. After the
change, open a fresh SSH connection on each required management path before
continuing. An existing SSH session can keep working through conntrack even
when new connections are blocked.

This `CONFIG_DB` example permits BGP, SSH, SNMP and metrics from the specified
sources. Replace the documentation prefixes and include every other service
your switch needs:

```json
{
  "ACL_TABLE": {
    "BGP_CTRL_V4": {
      "type": "CTRLPLANE",
      "policy_desc": "BGP peers, IPv4",
      "stage": "ingress",
      "services": ["BGP"]
    },
    "BGP_CTRL_V6": {
      "type": "CTRLPLANE",
      "policy_desc": "BGP peers, IPv6",
      "stage": "ingress",
      "services": ["BGP"]
    },
    "SSH_CTRL_V4": {
      "type": "CTRLPLANE",
      "policy_desc": "SSH management, IPv4",
      "stage": "ingress",
      "services": ["SSH"]
    },
    "SSH_CTRL_V6": {
      "type": "CTRLPLANE",
      "policy_desc": "SSH management, IPv6",
      "stage": "ingress",
      "services": ["SSH"]
    },
    "SNMP_CTRL_V4": {
      "type": "CTRLPLANE",
      "policy_desc": "SNMP management, IPv4",
      "stage": "ingress",
      "services": ["SNMP"]
    },
    "SNMP_CTRL_V6": {
      "type": "CTRLPLANE",
      "policy_desc": "SNMP management, IPv6",
      "stage": "ingress",
      "services": ["SNMP"]
    },
    "METRICS_CTRL_V4": {
      "type": "CTRLPLANE",
      "policy_desc": "Metrics scraping, IPv4",
      "stage": "ingress",
      "services": ["METRICS"]
    },
    "METRICS_CTRL_V6": {
      "type": "CTRLPLANE",
      "policy_desc": "Metrics scraping, IPv6",
      "stage": "ingress",
      "services": ["METRICS"]
    }
  },
  "ACL_RULE": {
    "BGP_CTRL_V4|RULE_0": {
      "PRIORITY": "9999",
      "PACKET_ACTION": "ACCEPT",
      "SRC_IP": "192.0.2.1/32"
    },
    "BGP_CTRL_V6|RULE_0": {
      "PRIORITY": "9999",
      "PACKET_ACTION": "ACCEPT",
      "SRC_IPV6": "2001:db8::1/128"
    },
    "SSH_CTRL_V4|RULE_0": {
      "PRIORITY": "9999",
      "PACKET_ACTION": "ACCEPT",
      "SRC_IP": "192.0.2.0/24"
    },
    "SSH_CTRL_V6|RULE_0": {
      "PRIORITY": "9999",
      "PACKET_ACTION": "ACCEPT",
      "SRC_IPV6": "2001:db8::/64"
    },
    "SNMP_CTRL_V4|RULE_0": {
      "PRIORITY": "9999",
      "PACKET_ACTION": "ACCEPT",
      "SRC_IP": "192.0.2.0/24"
    },
    "SNMP_CTRL_V6|RULE_0": {
      "PRIORITY": "9999",
      "PACKET_ACTION": "ACCEPT",
      "SRC_IPV6": "2001:db8::/64"
    },
    "METRICS_CTRL_V4|RULE_0": {
      "PRIORITY": "9999",
      "PACKET_ACTION": "ACCEPT",
      "SRC_IP": "192.0.2.0/24"
    },
    "METRICS_CTRL_V6|RULE_0": {
      "PRIORITY": "9999",
      "PACKET_ACTION": "ACCEPT",
      "SRC_IPV6": "2001:db8::/64"
    }
  }
}
```

Keep IPv4 and IPv6 rules in separate tables: `caclmgrd` determines a table's
address family from its rules. Omit the `*_V6` tables only when IPv6 management
is not used; the default DROP applies to both families.

Evidence: [#47 comment 7348045552](https://github.com/kamelnetworks/sonic-buildimage/issues/47#issuecomment-7348045552),
reported against sonic-host-services#5.
