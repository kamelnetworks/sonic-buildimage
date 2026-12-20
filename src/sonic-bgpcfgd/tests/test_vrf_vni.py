import sys
from unittest.mock import MagicMock, call

from . import swsscommon_test

sys.modules.setdefault("swsscommon", swsscommon_test)
sys.modules.setdefault("swsscommon.swsscommon", swsscommon_test.swsscommon)

from bgpcfgd.directory import Directory
from bgpcfgd.managers_vrf_vni import VrfVniMgr


def constructor():
    common_objs = {
        'directory': Directory(),
        'cfg_mgr':   MagicMock(),
        'tf':        MagicMock(),
        'constants': {},
    }
    return VrfVniMgr(common_objs, "CONFIG_DB", "VRF")


def pushed(m):
    cmds = [c.args[0] for c in m.cfg_mgr.push_list.call_args_list]
    m.cfg_mgr.push_list.reset_mock()
    return cmds


def test_add_vrf_vni_map_reaches_frr():
    """#362: 'config vrf add_vrf_vni_map' writes VRF|<vrf> vni. In separated
    mode nothing pushed it to FRR, so zebra kept the VNI as an L2VNI."""
    m = constructor()
    assert m.set_handler("Vrf352", {"vni": "19521"})
    assert pushed(m) == [["vrf Vrf352", " vni 19521", "exit-vrf"]]


def test_vrf_without_vni_or_vni_zero_pushes_nothing():
    m = constructor()
    assert m.set_handler("Vrf352", {})
    assert m.set_handler("Vrf352", {"vni": "0"})
    assert m.set_handler("Vrf352", {"fallback": "false"})
    assert pushed(m) == []


def test_repeated_set_is_idempotent():
    m = constructor()
    m.set_handler("Vrf352", {"vni": "19521"})
    pushed(m)
    m.set_handler("Vrf352", {"vni": "19521", "fallback": "false"})
    assert pushed(m) == []


def test_change_vni_replaces_old_one():
    m = constructor()
    m.set_handler("Vrf352", {"vni": "19521"})
    pushed(m)
    m.set_handler("Vrf352", {"vni": "19522"})
    assert pushed(m) == [["vrf Vrf352", " no vni 19521", " vni 19522", "exit-vrf"]]


def test_del_vrf_vni_map_removes_vni():
    """'config vrf del_vrf_vni_map' sets vni to 0."""
    m = constructor()
    m.set_handler("Vrf352", {"vni": "19521"})
    pushed(m)
    m.set_handler("Vrf352", {"vni": "0"})
    assert pushed(m) == [["vrf Vrf352", " no vni 19521", "exit-vrf"]]
    assert m.vrf_vni == {}


def test_vrf_delete_removes_vni():
    m = constructor()
    m.set_handler("Vrf352", {"vni": "19521"})
    pushed(m)
    m.del_handler("Vrf352")
    assert pushed(m) == [["vrf Vrf352", " no vni 19521", "exit-vrf"]]
    m.del_handler("Vrf352")
    m.del_handler("Vrf999")
    assert pushed(m) == []


def test_invalid_vni_is_ignored():
    m = constructor()
    for bad in ("abc", "16777216", "-1", "1; reload"):
        assert m.set_handler("Vrf352", {"vni": bad})
    assert pushed(m) == []
