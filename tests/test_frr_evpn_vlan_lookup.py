"""Regression for VLAN-to-VNI attribution using the shipped FRR sources."""
import ctypes
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
FRR = ROOT / 'src/sonic-frr'
FILES = ('zebra/zebra_evpn.c', 'zebra/zebra_vxlan.c', 'zebra/zebra_vxlan_if.c')


def function(source, signature):
    start = source.index('\n' + signature) + 1
    end = source.index('\n}', start) + len('\n}')
    return source[start:end]


@pytest.fixture(scope='module')
def lookup(tmp_path_factory):
    compiler = shutil.which('cc')
    if not compiler or not (FRR / 'frr/.git').exists():
        pytest.skip('requires a C compiler and the pinned src/sonic-frr/frr submodule')

    work = tmp_path_factory.mktemp('frr_vlan_lookup')
    for name in FILES:
        target = work / name
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(subprocess.check_output(
            ['git', 'show', 'HEAD:' + name], cwd=FRR / 'frr',
        ))
    for name in (FRR / 'patch/series').read_text().splitlines():
        if name.strip() and not name.startswith('#'):
            subprocess.run(
                ['git', 'apply', *('--include=' + path for path in FILES), str(FRR / 'patch' / name)],
                cwd=work, check=True, capture_output=True,
            )

    evpn, vxlan, vxlan_if = [(work / path).read_text() for path in FILES]
    # Stub the namespace and hash stores. The lookup entry points, callbacks,
    # and single-VNI fallback are the actual FRR functions from the patch stack.
    harness = r'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>

typedef unsigned int vni_t;
typedef unsigned short vlanid_t;
enum { ZEBRA_IF_BRIDGE, ZEBRA_IF_VLAN, ZEBRA_IF_VXLAN };
enum { NS_WALK_CONTINUE, NS_WALK_STOP };
struct interface;
struct zebra_vxlan_vni { vni_t vni; };
struct zebra_l2info_vlan { vlanid_t vid; };
struct zebra_if {
    int zif_type;
    bool aware;
    struct { struct interface *br_if; } brslave_info;
    struct { struct zebra_l2info_vlan vl; } l2info;
    struct zebra_vxlan_vni vni;
};
struct interface { struct zebra_if *info; bool operative; };
struct zebra_evpn { vni_t vni; };
struct zebra_l3vni { vni_t vni; };
struct zebra_from_svi_param {
    struct interface *br_if;
    struct zebra_if *zif;
    struct zebra_evpn *zevpn;
    struct zebra_l3vni *zl3vni;
    vlanid_t vid;
    bool bridge_vlan_aware;
};

#define IS_ZEBRA_IF_BRIDGE_VLAN_AWARE(zif) ((zif)->aware)
#define IS_ZEBRA_IF_BRIDGE(ifp) ((ifp)->info->zif_type == ZEBRA_IF_BRIDGE)
#define IS_ZEBRA_IF_VLAN(ifp) ((ifp)->info->zif_type == ZEBRA_IF_VLAN)
#define IS_ZEBRA_VXLAN_IF_VNI(zif) ((zif)->zif_type == ZEBRA_IF_VXLAN)
static struct interface tunnel;
static struct zebra_evpn l2 = {10999};
static struct zebra_l3vni l3 = {10999};

static vni_t zebra_l2_bridge_if_vni_find(struct zebra_if *zif, vlanid_t vid)
{
    assert(zif->aware);
    return vid == 3999 ? 10999 : 0;
}

static struct zebra_vxlan_vni *zebra_vxlan_if_vni_find(struct zebra_if *zif, vni_t key)
{
    assert(key == 0);
    return &zif->vni;
}

static struct zebra_evpn *zebra_evpn_lookup(vni_t vni) { return vni == 10999 ? &l2 : NULL; }
static struct zebra_l3vni *zl3vni_lookup(vni_t vni) { return vni == 10999 ? &l3 : NULL; }
static bool if_is_operative(struct interface *ifp) { return ifp->operative; }

static void zebra_ns_ifp_walk_all(int (*callback)(struct interface *, void *), void *arg)
{
    callback(&tunnel, arg);
}
'''
    bindings = r'''
vni_t resolve_vlan(int l3_lookup, int aware, vlanid_t vid)
{
    struct zebra_if bridge_info = {.zif_type = ZEBRA_IF_BRIDGE, .aware = aware};
    struct interface bridge = {.info = &bridge_info, .operative = true};
    struct zebra_if vxlan_info = {
        .zif_type = ZEBRA_IF_VXLAN, .brslave_info.br_if = &bridge, .vni.vni = 10999,
    };
    struct zebra_if svi_info = {.zif_type = ZEBRA_IF_VLAN, .l2info.vl.vid = vid};
    struct interface svi = {.info = &svi_info, .operative = true};

    tunnel = (struct interface){.info = &vxlan_info, .operative = true};
    if (l3_lookup) {
        struct zebra_l3vni *match = zl3vni_from_svi(&svi, &bridge);
        return match ? match->vni : 0;
    }
    struct zebra_evpn *match = zebra_evpn_map_vlan(&svi, &bridge, vid);
    return match ? match->vni : 0;
}
'''
    source = work / 'lookup.c'
    source.write_text('\n'.join((
        harness,
        function(vxlan_if, 'vni_t zebra_vxlan_if_access_vlan_vni_find('),
        function(evpn, 'static int zebra_evpn_map_vlan_ns('),
        function(evpn, 'struct zebra_evpn *zebra_evpn_map_vlan('),
        function(vxlan, 'static int zl3vni_from_svi_ns('),
        function(vxlan, 'static struct zebra_l3vni *zl3vni_from_svi('),
        bindings,
    )))
    library = work / 'lookup.so'
    subprocess.run(
        [compiler, '-std=gnu11', '-Werror', '-Wall', '-Wextra', '-Wno-unused-parameter', '-shared',
         '-fPIC', str(source), '-o', str(library)], check=True, capture_output=True,
    )
    module = ctypes.CDLL(str(library))
    module.resolve_vlan.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_ushort)
    module.resolve_vlan.restype = ctypes.c_uint
    return module.resolve_vlan


@pytest.mark.parametrize('l3_lookup', [0, 1], ids=['MAC', 'SVI'])
@pytest.mark.parametrize(('aware', 'vid', 'expected'), [
    (True, 901, 0),        # The bridge's one VXLAN device belongs to another VLAN.
    (True, 3999, 10999),  # Mapped VLAN still reaches its VNI through the hash.
    (False, 0, 10999),    # Traditional single-VLAN bridge still uses the walk.
])
def test_vlan_to_vni_lookup(lookup, l3_lookup, aware, vid, expected):
    assert lookup(l3_lookup, aware, vid) == expected
