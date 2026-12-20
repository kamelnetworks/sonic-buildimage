from .log import log_info, log_warn
from .manager import Manager


class VrfVniMgr(Manager):
    """ Push the L3VNI of a CONFIG_DB VRF (VRF|<name> vni) to FRR.

        zebra only treats a VNI as an L3VNI when its VRF carries "vni <N>".
        Without it the VNI stays an L2VNI, so type-5 routes are not
        imported or exported for the VRF. The startup template renders the
        mapping; this manager follows live changes such as
        "config vrf add_vrf_vni_map" and "del_vrf_vni_map".

        The commands go through vtysh, which routes the VRF "vni" command
        to mgmtd: in this FRR the zebra VTY does not accept it.
    """
    def __init__(self, common_objs, db, table):
        """
        Initialize the object
        :param common_objs: common object dictionary
        :param db: name of the db
        :param table: name of the table in the db
        """
        super(VrfVniMgr, self).__init__(
            common_objs,
            [],
            db,
            table,
        )
        self.vrf_vni = {}

    @staticmethod
    def __get_vni(data):
        vni = str(data.get('vni', '0')).strip()
        if vni in ('', '0'):
            return None
        if not vni.isdigit() or not 1 <= int(vni) <= 16777215:
            return False
        return str(int(vni))

    def set_handler(self, key, data):
        """ Implementation of 'SET' command for this class """
        vni = self.__get_vni(data)
        if vni is False:
            log_warn("VrfVniMgr: ignore invalid vni '%s' for VRF '%s'" % (data.get('vni'), key))
            return True
        old_vni = self.vrf_vni.get(key)
        if vni == old_vni:
            return True
        cmds = ["vrf %s" % key]
        if old_vni is not None:
            # zebra keeps one L3VNI per VRF: drop the old one first.
            cmds.append(" no vni %s" % old_vni)
        if vni is not None:
            cmds.append(" vni %s" % vni)
        cmds.append("exit-vrf")
        self.cfg_mgr.push_list(cmds)
        if vni is None:
            del self.vrf_vni[key]
            log_info("VrfVniMgr: scheduled removal of vni %s from VRF '%s'" % (old_vni, key))
        else:
            self.vrf_vni[key] = vni
            log_info("VrfVniMgr: scheduled vni %s for VRF '%s'" % (vni, key))
        return True

    def del_handler(self, key):
        """ Implementation of 'DEL' command for this class """
        old_vni = self.vrf_vni.pop(key, None)
        if old_vni is None:
            return
        self.cfg_mgr.push_list(["vrf %s" % key, " no vni %s" % old_vni, "exit-vrf"])
        log_info("VrfVniMgr: scheduled removal of vni %s from deleted VRF '%s'" % (old_vni, key))
