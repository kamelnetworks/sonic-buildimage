import copy
import re
from unittest.mock import MagicMock, NonCallableMagicMock, patch

import pytest

def mock_is_vrf_name_valid(name):
    return (isinstance(name, str) and name not in ('.', '..') and
            re.fullmatch(r'[A-Za-z0-9_.][A-Za-z0-9_.-]{0,14}', name) is not None)

def mock_is_interface_name_valid(name):
    return isinstance(name, str) and 0 < len(name) < 16

swsscommon_module_mock = MagicMock(
    ConfigDBConnector=NonCallableMagicMock,
    isInterfaceNameValid=mock_is_interface_name_valid,
    isVrfNameValid=mock_is_vrf_name_valid)
# because can’t use dotted names directly in a call, have to create a dictionary and unpack it using **:
mockmapping = {'swsscommon.swsscommon': swsscommon_module_mock}

@patch.dict('sys.modules', **mockmapping)
def test_contructor():
    from frrcfgd.frrcfgd import BGPConfigDaemon
    daemon = BGPConfigDaemon()
    daemon.start()
    for table, hdlr in daemon.table_handler_list:
        daemon.config_db.subscribe.assert_any_call(table, hdlr)
    daemon.config_db.pubsub.psubscribe.assert_called_once()
    assert(daemon.config_db.sub_thread.is_alive() == True)
    daemon.stop()
    daemon.config_db.pubsub.punsubscribe.assert_called_once()
    assert(daemon.config_db.sub_thread.is_alive() == False)

@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command')
def test_bgp_key_and_asn_validation(run_cmd):
    from frrcfgd.frrcfgd import BGPConfigDaemon
    daemon = BGPConfigDaemon()
    normalize_key = daemon._BGPConfigDaemon__normalize_bgp_table_key
    asn_is_valid = daemon._BGPConfigDaemon__bgp_asn_is_valid
    validate_input = daemon._BGPConfigDaemon__validate_bgp_table_input

    assert normalize_key('BGP_NEIGHBOR', 'default|FC00:10::1') == 'default|fc00:10::1'
    assert normalize_key('BGP_NEIGHBOR', 'default|1234') == 'default|1234'
    assert normalize_key('BGP_NEIGHBOR', 'default|Ethernet0') == 'default|Ethernet0'
    assert normalize_key('BGP_PEER_GROUP', 'Vrf-RED_1|PG_V4-1') == 'Vrf-RED_1|PG_V4-1'
    assert normalize_key('BGP_NEIGHBOR_AF', 'default|10.0.0.1|ipv4_unicast') == \
        'default|10.0.0.1|ipv4_unicast'
    assert normalize_key('BGP_GLOBALS_AF', 'default|l2vpn_evpn') == \
        'default|l2vpn_evpn'
    assert normalize_key('ROUTE_REDISTRIBUTE', 'default|static|bgp|ipv6') == \
        'default|static|bgp|ipv6'

    for table, key in (
            ('BGP_NEIGHBOR', None),
            ('BGP_NEIGHBOR', 'vrf name|10.0.0.1'),
            ('BGP_NEIGHBOR', 'default|peer name'),
            ('BGP_PEER_GROUP', 'default|peer' + chr(39) + 'name'),
            ('BGP_NEIGHBOR_AF', 'default|10.0.0.1'),
            ('BGP_GLOBALS', 'default|extra'),
            ('BGP_GLOBALS_AF', 'default|ipv4_unicast' + chr(39) + '-c-bad'),
            ('BGP_NEIGHBOR_AF', 'default|10.0.0.1|ipv4_multicast'),
            ('ROUTE_REDISTRIBUTE', 'default|static|bgp|l2vpn')):
        assert normalize_key(table, key) is None

    for value in (1, '4294967295'):
        assert asn_is_valid(value)
    for value in (True, 0, '4294967296', '65000x', '9' * 5000):
        assert not asn_is_valid(value)

    assert validate_input('BGP_NEIGHBOR', 'default|10.0.0.1',
                          {'name': 'Edge peer "A"',
                           'shutdown_message': 'planned maintenance'}) == \
        'default|10.0.0.1'

    daemon.metadata_asn = '65000'
    daemon.metadata_handler('DEVICE_METADATA', 'localhost',
                            {'bgp_asn': "65000' -c 'bad"})
    assert daemon.metadata_asn == '65000'

    daemon.bgp_global_handler('BGP_GLOBALS', 'vrf name', {'local_asn': '65000'})
    daemon.bgp_global_handler('BGP_GLOBALS', 'default', {'local_asn': '0'})
    daemon.bgp_global_handler('BGP_GLOBALS', 'default', {'confed_id': '0'})
    daemon.bgp_global_handler('BGP_GLOBALS', 'default',
                              {'confed_peers': ['65001', "65002' -c 'bad"]})
    daemon.bgp_neighbor_handler('BGP_NEIGHBOR', 'default|peer name', {'asn': '65001'})
    daemon.bgp_neighbor_handler('BGP_NEIGHBOR', 'default|10.0.0.1', {'asn': '65001x'})
    daemon.bgp_neighbor_handler('BGP_PEER_GROUP', 'default|PG1', {'local_asn': '0'})
    daemon.bgp_neighbor_handler('BGP_NEIGHBOR', 'default|10.0.0.1',
                                {'peer_group_name': "PG1' -c 'bad"})
    daemon.bgp_neighbor_handler('BGP_NEIGHBOR', 'default|10.0.0.1',
                                {'name': 'edge peer\nexit'})
    daemon.bgp_neighbor_handler('BGP_PEER_GROUP', 'default|PG1',
                                {'auth_password': 'secret\nexit'})
    daemon.bgp_table_handler_common('BGP_GLOBALS_LISTEN_PREFIX', 'default|10.0.0.0/24',
                                    {'peer_group': 'PG1\nbad'})
    run_cmd.assert_not_called()
    assert daemon.bgp_message.empty()
    assert not daemon.table_data_cache


@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command')
def test_empty_confed_peers_runtime_update_is_normalized(run_cmd):
    from frrcfgd.frrcfgd import BGPConfigDaemon
    daemon = BGPConfigDaemon()
    update_bgp = MagicMock()
    daemon._BGPConfigDaemon__update_bgp = update_bgp

    daemon.bgp_global_handler(
        'BGP_GLOBALS', 'default',
        {'local_asn': '65000', 'confed_peers': ['']})

    key, del_table, table, data = daemon.bgp_message.get_nowait()
    assert (key, del_table, table) == ('default', False, 'BGP_GLOBALS')
    assert data['local_asn'].data == '65000'
    assert data['confed_peers'].data == []
    update_bgp.assert_called_once()


@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command')
def test_unified_replay_validates_bgp_keys_and_asns(run_cmd):
    from frrcfgd.frrcfgd import BGPConfigDaemon
    daemon = BGPConfigDaemon()
    daemon.config_db.serialize_key.side_effect = (
        lambda key: '|'.join(key) if isinstance(key, tuple) else key)
    replay_entry = daemon._BGPConfigDaemon__replay_table_entry

    for table, key, data in (
            ('BGP_NEIGHBOR', ('vrf name', '10.0.0.1'), {'asn': '65001'}),
            ('BGP_NEIGHBOR', ('default', 'peer name'), {'asn': '65001'}),
            ('BGP_NEIGHBOR', ('default', '10.0.0.1'), {'asn': "65001' -c 'bad"}),
            ('BGP_NEIGHBOR', ('default', '10.0.0.1'),
             {'peer_group_name': "PG1' -c 'bad"}),
            ('BGP_NEIGHBOR', ('default', '10.0.0.1'),
             {'name': 'edge peer\nexit'}),
            ('BGP_GLOBALS_LISTEN_PREFIX', ('default', '10.0.0.0/24'),
             {'peer_group': 'PG1\nbad'}),
            ('BGP_GLOBALS', 'default', {'local_asn': '0'})):
        replay_entry(table, key, data)

    run_cmd.assert_not_called()
    assert daemon.bgp_message.empty()
    assert not daemon.table_data_cache

    update_bgp = MagicMock()
    daemon._BGPConfigDaemon__update_bgp = update_bgp
    replay_entry('BGP_NEIGHBOR', ('default', 'FC00:10::1'), {'asn': '65001'})
    key, del_table, table, data = daemon.bgp_message.get_nowait()
    assert (key, del_table, table) == ('default|fc00:10::1', False, 'BGP_NEIGHBOR')
    assert data['asn'].data == '65001'
    assert data['asn'].op == 1
    update_bgp.assert_called_once()

    update_bgp.reset_mock()
    replay_entry('BGP_GLOBALS', 'default',
                 {'local_asn': '65000', 'confed_peers': ['']})
    key, del_table, table, data = daemon.bgp_message.get_nowait()
    assert (key, del_table, table) == ('default', False, 'BGP_GLOBALS')
    assert data['local_asn'].data == '65000'
    assert data['confed_peers'].data == []
    update_bgp.assert_called_once()


@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command')
def test_dequeue_revalidates_dependent_bgp_updates(run_cmd):
    from frrcfgd.frrcfgd import BGPConfigDaemon, CachedDataWithOp
    daemon = BGPConfigDaemon()
    daemon.config_db.serialize_key.side_effect = (
        lambda key: '|'.join(key) if isinstance(key, tuple) else key)
    daemon.config_db.get_table.return_value = {
        ('default', '10.0.0.0/24\nexit'): {'peer_group': 'PG1'},
    }
    apply_dep = daemon._BGPConfigDaemon__apply_dep_vrf_table
    update_bgp = daemon._BGPConfigDaemon__update_bgp

    apply_dep('default', 'BGP_GLOBALS_LISTEN_PREFIX',
              match=lambda data: data.get('peer_group') == 'PG1')
    changed = []
    update_bgp(changed)
    assert changed == []

    daemon.bgp_message.put((
        'default|10.0.0.1', False, 'BGP_NEIGHBOR',
        {'name': CachedDataWithOp('edge peer\nexit',
                                  CachedDataWithOp.OP_ADD)}))
    update_bgp(changed)
    assert changed == []
    run_cmd.assert_not_called()

class CmdMapTestInfo:
    data_buf = {}
    def __init__(self, table, key, data, exp_cmd, no_del = False, neg_cmd = None,
                 chk_data = None, daemons = None, ignore_tail = False):
        self.table_name = table
        self.key = key
        self.data = data
        self.vtysh_cmd = exp_cmd
        self.no_del = no_del
        self.vtysh_neg_cmd = neg_cmd
        self.chk_data = chk_data
        self.daemons = daemons
        self.ignore_tail = ignore_tail
    @classmethod
    def add_test_data(cls, test):
        assert(isinstance(test.data, dict))
        cls.data_buf.setdefault(
                test.table_name, {}).setdefault(test.key, {}).update(test.data)
    @classmethod
    def del_test_data(cls, test):
        assert(test.table_name in cls.data_buf and
               test.key in cls.data_buf[test.table_name])
        cache_data = cls.data_buf[test.table_name][test.key]
        assert(isinstance(test.data, dict))
        for k, v in test.data.items():
            assert(k in cache_data and cache_data[k] == v)
            del(cache_data[k])
    @classmethod
    def get_test_data(cls, test):
        assert(test.table_name in cls.data_buf and
               test.key in cls.data_buf[test.table_name])
        return copy.deepcopy(cls.data_buf[test.table_name][test.key])
    @staticmethod
    def compose_vtysh_cmd(cmd_list, negtive = False):
        result = ['vtysh']
        for cmd in cmd_list:
            cmd = cmd.format('no ' if negtive else '')
            result += ['-c', cmd]
        return result
    def check_running_cmd(self, mock, is_del):
        if is_del:
            vtysh_cmd = self.vtysh_cmd if self.vtysh_neg_cmd is None else self.vtysh_neg_cmd
        else:
            vtysh_cmd = self.vtysh_cmd
        if callable(vtysh_cmd):
            cmds = []
            for call in mock.call_args_list:
                assert(call[0][0] == self.table_name)
                cmds.append(call[0][1])
            vtysh_cmd(is_del, cmds, self.chk_data)
        else:
            if self.ignore_tail is None:
                mock.assert_called_with(self.table_name, self.compose_vtysh_cmd(vtysh_cmd, is_del),
                                        True, self.daemons)
            else:
                mock.assert_called_with(self.table_name, self.compose_vtysh_cmd(vtysh_cmd, is_del),
                                        True, self.daemons, self.ignore_tail)

def hdl_confed_peers_cmd(is_del, cmd_list, chk_data):
    assert(len(chk_data) >= len(cmd_list))
    if is_del:
        chk_data = list(reversed(chk_data))
    for idx, cmd in enumerate(cmd_list):
        # cmd is now a list: ['vtysh', '-c', ..., '-c', last_cmd]
        # Extract last -c value
        last_cmd = cmd[-1] if isinstance(cmd, list) else re.findall(r"-c\s+'([^']+)'\s*", cmd)[-1]
        neg_cmd = False
        if last_cmd.startswith('no '):
            neg_cmd = True
            last_cmd = last_cmd[len('no '):]
        assert(last_cmd.startswith('bgp confederation peers '))
        peer_set = set(last_cmd[len('bgp confederation peers '):].split())
        if is_del or (len(chk_data) >= 3 and idx == 0):
            assert(neg_cmd)
        else:
            assert(not neg_cmd)
        assert(peer_set == chk_data[idx])

conf_cmd = 'configure terminal'
conf_bgp_cmd = lambda vrf, asn: [conf_cmd, 'router bgp %d vrf %s' % (asn, vrf)]
conf_no_bgp_cmd = lambda vrf, asn: [conf_cmd, 'no router bgp %d%s' % (asn, '' if vrf == 'default' else ' vrf %s' % vrf)]
conf_bgp_dft_cmd = lambda vrf, asn: conf_bgp_cmd(vrf, asn) + ['no bgp default ipv4-unicast']
conf_bgp_af_cmd = lambda vrf, asn, af: conf_bgp_cmd(vrf, asn) + ['address-family %s %s' % (af, 'evpn' if af == 'l2vpn' else 'unicast')]

bgp_globals_data = [
        CmdMapTestInfo('BGP_GLOBALS', 'default', {'local_asn': 100},
                       conf_bgp_dft_cmd('default', 100), False, conf_no_bgp_cmd('default', 100), None, None, None),
        CmdMapTestInfo('BGP_GLOBALS', 'default', {'router_id': '1.1.1.1'},
                       conf_bgp_cmd('default', 100) + ['{}bgp router-id 1.1.1.1']),
        CmdMapTestInfo('BGP_GLOBALS', 'default', {'load_balance_mp_relax': 'true'},
                       conf_bgp_cmd('default', 100) + ['{}bgp bestpath as-path multipath-relax ']),
        CmdMapTestInfo('BGP_GLOBALS', 'default', {'as_path_mp_as_set': 'true'},
                       conf_bgp_cmd('default', 100) + ['bgp bestpath as-path multipath-relax as-set'], False,
                       conf_bgp_cmd('default', 100) + ['bgp bestpath as-path multipath-relax ']),
        CmdMapTestInfo('BGP_GLOBALS', 'default', {'always_compare_med': 'false'},
                       conf_bgp_cmd('default', 100) + ['no bgp always-compare-med']),
        CmdMapTestInfo('BGP_GLOBALS', 'default', {'external_compare_router_id': 'true'},
                       conf_bgp_cmd('default', 100) + ['{}bgp bestpath compare-routerid']),
        CmdMapTestInfo('BGP_GLOBALS', 'default', {'ignore_as_path_length': 'true'},
                       conf_bgp_cmd('default', 100) + ['{}bgp bestpath as-path ignore']),
        CmdMapTestInfo('BGP_GLOBALS', 'default', {'graceful_restart_enable': 'true'},
                       conf_bgp_cmd('default', 100) + ['{}bgp graceful-restart']),
        CmdMapTestInfo('BGP_GLOBALS', 'default', {'gr_restart_time': '10'},
                       conf_bgp_cmd('default', 100) + ['{}bgp graceful-restart restart-time 10']),
        CmdMapTestInfo('BGP_GLOBALS', 'default', {'gr_stale_routes_time': '20'},
                       conf_bgp_cmd('default', 100) + ['{}bgp graceful-restart stalepath-time 20']),
        CmdMapTestInfo('BGP_GLOBALS', 'default', {'gr_preserve_fw_state': 'true'},
                       conf_bgp_cmd('default', 100) + ['{}bgp graceful-restart preserve-fw-state']),
        CmdMapTestInfo('BGP_GLOBALS_AF', 'default|ipv4_unicast', {'ebgp_route_distance': '100',
                                                                  'ibgp_route_distance': '115',
                                                                  'local_route_distance': '238'},
                       conf_bgp_af_cmd('default', 100, 'ipv4') + ['{}distance bgp 100 115 238']),
        CmdMapTestInfo('BGP_GLOBALS_AF', 'default|ipv6_unicast', {'autort': 'rfc8365-compatible'},
                       conf_bgp_af_cmd('default', 100, 'ipv6') + ['{}autort rfc8365-compatible']),
        CmdMapTestInfo('BGP_GLOBALS_AF', 'default|ipv6_unicast', {'advertise-all-vni': 'true'},
                       conf_bgp_af_cmd('default', 100, 'ipv6') + ['{}advertise-all-vni']),
        CmdMapTestInfo('BGP_GLOBALS_AF', 'default|ipv6_unicast', {'advertise-svi-ip': 'true'},
                       conf_bgp_af_cmd('default', 100, 'ipv6') + ['{}advertise-svi-ip']),
        CmdMapTestInfo('BGP_GLOBALS', 'Vrf_red', {'local_asn': 200},
                       conf_bgp_dft_cmd('Vrf_red', 200), False, conf_no_bgp_cmd('Vrf_red', 200), None, None, None),
        CmdMapTestInfo('BGP_GLOBALS', 'Vrf_red', {'med_confed': 'true'},
                       conf_bgp_cmd('Vrf_red', 200) + ['{}bgp bestpath med confed']),
        CmdMapTestInfo('BGP_GLOBALS', 'Vrf_red', {'confed_peers': ['2', '10', '5']},
                       hdl_confed_peers_cmd, True, None, [{'2', '10', '5'}]),
        CmdMapTestInfo('BGP_GLOBALS', 'Vrf_red', {'confed_peers': ['10', '8']},
                       hdl_confed_peers_cmd, False, None, [{'2', '5'}, {'8'}, {'10', '8'}]),
        CmdMapTestInfo('BGP_GLOBALS', 'Vrf_red', {'keepalive': '300', 'holdtime': '900'},
                       conf_bgp_cmd('Vrf_red', 200) + ['{}timers bgp 300 900']),
        CmdMapTestInfo('BGP_GLOBALS', 'Vrf_red', {'max_med_admin': 'true', 'max_med_admin_val': '20'},
                       conf_bgp_cmd('Vrf_red', 200) + ['{}bgp max-med administrative 20']),
        CmdMapTestInfo('BGP_GLOBALS_AF', 'Vrf_red|ipv4_unicast', {'import_vrf': 'Vrf_test'},
                       conf_bgp_af_cmd('Vrf_red', 200, 'ipv4') + ['{}import vrf Vrf_test']),
        CmdMapTestInfo('BGP_GLOBALS_AF', 'Vrf_red|ipv6_unicast', {'import_vrf_route_map': 'test_map'},
                       conf_bgp_af_cmd('Vrf_red', 200, 'ipv6') + ['{}import vrf route-map test_map']),
]

# Add admin status test cases for BGP_NEIGHBOR_AF and BGP_PEER_GROUP_AF
address_families = ['ipv4', 'ipv6', 'l2vpn']
admin_states = [
    ('true', '{}neighbor {} activate'),
    ('false', '{}no neighbor {} activate'),
    ('up', '{}neighbor {} activate'),
    ('down', '{}no neighbor {} activate')
]

def create_af_test_data(table_name):
    # Start with BGP globals setup
    test_data = [
        CmdMapTestInfo('BGP_GLOBALS', 'default',
                      {'local_asn': '100'},
                      conf_bgp_dft_cmd('default', 100),
                      ignore_tail=None)
    ]
    for af in address_families:
        af_key = f"{af}_{'evpn' if af == 'l2vpn' else 'unicast'}"
        if af == 'ipv4':
            entries = [('PG_IPV4_1', 'default')] if table_name == 'BGP_PEER_GROUP_AF' else \
                      [('10.0.0.1', 'default')]
        elif af == 'ipv6':
            entries = [('PG_IPV6_1', 'default')] if table_name == 'BGP_PEER_GROUP_AF' else \
                      [('2001:db8::1', 'default')]
        else:  # l2vpn case
            entries = [('PG_EVPN_1', 'default')] if table_name == 'BGP_PEER_GROUP_AF' else \
                      [('10.0.0.1', 'default')]

        for entry, vrf in entries:
            for status, cmd_template in admin_states:
                test_data.append(
                    CmdMapTestInfo(
                        table_name,
                        f'{vrf}|{entry}|{af_key}',
                        {'admin_status': status},
                        conf_bgp_af_cmd(vrf, 100, af) + [cmd_template.format('', entry)]
                    )
                )
    return test_data

# Create test data for both neighbor and peer group AF
neighbor_af_data = create_af_test_data('BGP_NEIGHBOR_AF')
peer_group_af_data = create_af_test_data('BGP_PEER_GROUP_AF')

# Create test data for neighbor shutdown
neighbor_shutdown_data = [
    # Set up BGP globals first
    CmdMapTestInfo('BGP_GLOBALS', 'default',
                  {'local_asn': '100'},
                  conf_bgp_dft_cmd('default', 100),
                  ignore_tail=None),
    # Then add neighbor shutdown configuration
    CmdMapTestInfo('BGP_NEIGHBOR', 'default|10.1.1.1',
                  {'admin_status': 'down', 'shutdown_message': 'maintenance'},
                  conf_bgp_cmd('default', 100) + ['{}neighbor 10.1.1.1 shutdown message maintenance']),
    CmdMapTestInfo('BGP_NEIGHBOR', 'default|10.1.1.2',
                  {'admin_status': 'false', 'shutdown_message': 'planned outage'},
                  conf_bgp_cmd('default', 100) + ['{}neighbor 10.1.1.2 shutdown message planned outage']),
    CmdMapTestInfo('BGP_NEIGHBOR', 'default|10.1.1.4',
                  {'admin_status': 'up'},
                  conf_bgp_cmd('default', 100) + ['{}no neighbor 10.1.1.4 shutdown']),
    CmdMapTestInfo('BGP_NEIGHBOR', 'default|10.1.1.5',
                  {'admin_status': 'true'},
                  conf_bgp_cmd('default', 100) + ['{}no neighbor 10.1.1.5 shutdown'])
]

@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command')
def data_set_del_test(test_data, run_cmd, skip_del=False):
    from frrcfgd.frrcfgd import BGPConfigDaemon
    daemon = BGPConfigDaemon()
    data_buf = {}
    # add data in list
    for test in test_data:
        run_cmd.reset_mock()
        hdlr = [h for t, h in daemon.table_handler_list if t == test.table_name]
        assert(len(hdlr) == 1)
        CmdMapTestInfo.add_test_data(test)
        hdlr[0](test.table_name, test.key, CmdMapTestInfo.get_test_data(test))
        test.check_running_cmd(run_cmd, False)

    if skip_del:
        return

    # delete data in reverse direction
    for test in reversed(test_data):
        if test.no_del:
            continue
        run_cmd.reset_mock()
        hdlr = [h for t, h in daemon.table_handler_list if t == test.table_name]
        assert(len(hdlr) == 1)
        CmdMapTestInfo.del_test_data(test)
        hdlr[0](test.table_name, test.key, CmdMapTestInfo.get_test_data(test))
        test.check_running_cmd(run_cmd, True)

def test_bgp_globals():
    data_set_del_test(bgp_globals_data)

def test_bgp_neighbor_af():
    # The neighbor AF test cases explicitly verify delete behavior, so skip the delete
    # verification data_set_del_test (else it would try the del of 'no ' commands as well and fail)
    data_set_del_test(neighbor_af_data, skip_del=True)

def test_bgp_peer_group_af():
    # The peer group AF test cases explicitly verify delete behavior, so skip the delete
    # verification data_set_del_test (else it would try the del of 'no ' commands as well and fail)
    data_set_del_test(peer_group_af_data, skip_del=True)

def test_bgp_neighbor_shutdown():
    # The neighbor shutdown msg test cases explicitly verify delete behavior, so skip the delete
    # verification data_set_del_test (else it would try the del of 'no ' commands as well and fail)
    data_set_del_test(neighbor_shutdown_data, skip_del=True)


@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command')
def test_bgp_neighbor_description_injection(run_cmd):
    """Regression test: shell metacharacters in BGP_NEIGHBOR description must be
    passed as a literal vtysh argument, not interpreted by a shell."""
    from frrcfgd.frrcfgd import BGPConfigDaemon
    daemon = BGPConfigDaemon()

    # Seed BGP_GLOBALS to set local ASN (reuse existing test data)
    globals_seed = bgp_globals_data[0]  # local_asn = 100
    CmdMapTestInfo.add_test_data(globals_seed)
    bgp_globals_hdlr = [h for t, h in daemon.table_handler_list if t == 'BGP_GLOBALS'][0]
    bgp_globals_hdlr('BGP_GLOBALS', globals_seed.key, CmdMapTestInfo.get_test_data(globals_seed))

    # Now test BGP_NEIGHBOR description with injection payload
    injection_payload = "'; id #"
    run_cmd.reset_mock()
    nbr_test = CmdMapTestInfo(
        'BGP_NEIGHBOR', 'default|10.0.0.1',
        {'name': injection_payload},
        conf_bgp_cmd('default', 100) + [
            'neighbor 10.0.0.1 description {}'.format(injection_payload)
        ]
    )
    CmdMapTestInfo.add_test_data(nbr_test)
    nbr_hdlr = [h for t, h in daemon.table_handler_list if t == 'BGP_NEIGHBOR'][0]
    nbr_hdlr('BGP_NEIGHBOR', nbr_test.key, CmdMapTestInfo.get_test_data(nbr_test))

    # Verify g_run_command was called with a list (shell=False path)
    assert run_cmd.called, "g_run_command was not called for BGP_NEIGHBOR description"
    for call in run_cmd.call_args_list:
        cmd = call[0][1]
        assert isinstance(cmd, list), \
            "command must be a list (shell=False), got string: {}".format(cmd)
        if any('description' in arg for arg in cmd):
            assert any(injection_payload in arg for arg in cmd), \
                "injection payload not found as literal arg: {}".format(cmd)


@pytest.mark.parametrize('vrf', ['default', 'Vrf_red'])
@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command', return_value=True)
def test_bgp_graceful_restart_startup_and_live(run_cmd, vrf):
    from pathlib import Path
    from jinja2 import Environment, FileSystemLoader
    from frrcfgd.frrcfgd import BGPConfigDaemon

    fields = {
        'local_asn': '65002',
        'graceful_restart_enable': 'true',
        'gr_restart_time': '180',
        'gr_stale_routes_time': '360',
        'gr_preserve_fw_state': 'true',
    }
    template_dir = Path(__file__).resolve().parents[1] / 'templates' / 'bgpd'
    env = Environment(loader=FileSystemLoader(template_dir))
    template = env.get_template('bgpd.conf.db.j2')
    expected = [
        'bgp graceful-restart stalepath-time 360',
        'bgp graceful-restart preserve-fw-state',
        'bgp graceful-restart',
        'bgp graceful-restart restart-time 180',
    ]

    result = template.render(BGP_GLOBALS={vrf: fields})
    startup_commands = [line.strip() for line in result.splitlines()
                        if line.strip().startswith('bgp graceful-restart')]
    assert startup_commands == expected

    daemon = BGPConfigDaemon()
    daemon.bgp_global_handler('BGP_GLOBALS', vrf, fields.copy())
    live_commands = [call.args[1][-1] for call in run_cmd.call_args_list
                     if call.args[1][-1].startswith('bgp graceful-restart')]
    assert live_commands == startup_commands

    # A fresh instance starts in helper mode with preservation off. A live
    # transition needs the explicit reset commands for those same defaults.
    reset_fields = {
        'local_asn': '65002',
        'graceful_restart_enable': 'false',
        'gr_preserve_fw_state': 'false',
    }
    assert 'bgp graceful-restart' not in template.render(BGP_GLOBALS={vrf: reset_fields})
    run_cmd.reset_mock()
    daemon.bgp_global_handler('BGP_GLOBALS', vrf, reset_fields.copy())
    assert [call.args[1][-1] for call in run_cmd.call_args_list] == [
        'no bgp graceful-restart stalepath-time 360',
        'no bgp graceful-restart preserve-fw-state',
        'no bgp graceful-restart',
        'no bgp graceful-restart restart-time 180',
    ]


def test_bgp_confederation_template():
    """Verify bgpd.conf.db.j2 renders 'bgp confederation identifier/peers'
    from BGP_GLOBALS, and emits nothing when confed is not configured."""
    from jinja2 import Environment, FileSystemLoader
    import os

    template_dir = os.path.join(os.path.dirname(__file__), '..', 'templates', 'bgpd')
    env = Environment(loader=FileSystemLoader(template_dir))
    env.filters['ipv4'] = lambda v: False
    env.filters['ipv6'] = lambda v: False

    template = env.get_template('bgpd.conf.db.j2')

    # Confederation in the default VRF and a non-default VRF. confed is a
    # per-instance knob (FRR installs it under BGP_NODE, which is shared by
    # 'router bgp <asn>' and 'router bgp <asn> vrf <vrf>'), and frrcfgd applies
    # it per VRF, so the template must render it for non-default VRFs too.
    result = template.render(
        BGP_GLOBALS={'default': {'local_asn': '65100',
                                 'confed_id': '100',
                                 'confed_peers': ['65101', '65102']},
                     'Vrf_red': {'local_asn': '65200',
                                 'confed_id': '200',
                                 'confed_peers': ['65201']}}
    )
    assert 'router bgp 65100' in result
    assert 'bgp confederation identifier 100' in result
    assert 'bgp confederation peers 65101 65102' in result
    # The non-default VRF confed lines are emitted under its own instance.
    vrf_section = result[result.index('router bgp 65200 vrf Vrf_red'):]
    assert 'bgp confederation identifier 200' in vrf_section
    assert 'bgp confederation peers 65201' in vrf_section

    # confed_id only, no peers -> identifier renders, no stray peers line.
    result = template.render(
        BGP_GLOBALS={'default': {'local_asn': '65100', 'confed_id': '100'}}
    )
    assert 'bgp confederation identifier 100' in result
    assert 'bgp confederation peers' not in result

    # Empty confed_peers list -> the |length > 0 guard suppresses the line.
    result = template.render(
        BGP_GLOBALS={'default': {'local_asn': '65100', 'confed_peers': []}}
    )
    assert 'bgp confederation peers' not in result

    # No confederation config -> no confederation lines emitted.
    result = template.render(
        BGP_GLOBALS={'default': {'local_asn': '65100'}}
    )
    assert 'bgp confederation' not in result


@pytest.mark.parametrize(('table', 'peer', 'ip_version'), [
    ('BGP_PEER_GROUP', 'overlay', None),
    ('BGP_NEIGHBOR', '192.0.2.21', 4),
    ('BGP_NEIGHBOR', '2001:db8::21', 6),
    ('BGP_NEIGHBOR', 'Ethernet112', None),
], ids=['peer-group', 'ipv4', 'ipv6', 'interface'])
@pytest.mark.parametrize('local_asn', ['65049', None], ids=['local-as', 'no-local-as'])
@pytest.mark.parametrize('no_prepend', ['true', 'false', None],
                         ids=['no-prepend-on', 'no-prepend-off', 'no-prepend-absent'])
@pytest.mark.parametrize('replace_as', ['true', 'false', None],
                         ids=['replace-as-on', 'replace-as-off', 'replace-as-absent'])
@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command', return_value=True)
def test_bgp_local_as_startup_and_live(run_cmd, table, peer, ip_version, local_asn, no_prepend, replace_as):
    from pathlib import Path
    from jinja2 import Environment, FileSystemLoader
    from frrcfgd.frrcfgd import BGPConfigDaemon

    peer_data = {'asn': '65049'}
    peer_data.update({field: value for field, value in (
        ('local_asn', local_asn),
        ('local_as_no_prepend', no_prepend),
        ('local_as_replace_as', replace_as),
    ) if value is not None})

    expected_lines = []
    prefix = f'neighbor {peer} local-as '
    if local_asn is not None:
        expected_line = prefix + local_asn
        if no_prepend == 'true':
            expected_line += ' no-prepend'
            if replace_as == 'true':
                expected_line += ' replace-as'
        expected_lines.append(expected_line)

    template_dir = Path(__file__).resolve().parents[1] / 'templates' / 'bgpd'
    env = Environment(loader=FileSystemLoader(template_dir))
    env.filters['ipv4'] = lambda value: value == peer and ip_version == 4
    env.filters['ipv6'] = lambda value: value == peer and ip_version == 6
    result = env.get_template('bgpd.conf.db.j2').render(
        BGP_GLOBALS={'default': {'local_asn': '65002'}},
        **{table: {('default', peer): peer_data}},
    )
    startup_lines = [line.strip() for line in result.splitlines() if line.strip().startswith(prefix)]
    assert startup_lines == expected_lines

    daemon = BGPConfigDaemon()
    daemon.bgp_asn['default'] = '65002'
    daemon.bgp_neighbor_handler(table, f'default|{peer}', peer_data.copy())
    live_commands = [call.args[1][-1].strip() for call in run_cmd.call_args_list]
    assert f'neighbor {peer} remote-as 65049' in live_commands
    assert [command for command in live_commands if command.removeprefix('no ').startswith(prefix)] == startup_lines


@pytest.mark.parametrize('new_no_prepend', ['false', None], ids=['disable', 'remove'])
@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command', return_value=True)
def test_bgp_local_as_live_update(run_cmd, new_no_prepend):
    from frrcfgd.frrcfgd import BGPConfigDaemon

    daemon = BGPConfigDaemon()
    daemon.bgp_asn['default'] = '65002'
    key = 'default|192.0.2.21'
    peer_data = {'asn': '65049', 'local_asn': '65049', 'local_as_replace_as': 'true'}
    daemon.bgp_neighbor_handler('BGP_NEIGHBOR', key, dict(peer_data, local_as_no_prepend='true'))

    if new_no_prepend is not None:
        peer_data['local_as_no_prepend'] = new_no_prepend
    run_cmd.reset_mock()
    daemon.bgp_neighbor_handler('BGP_NEIGHBOR', key, peer_data.copy())
    assert [call.args[1][-1].strip() for call in run_cmd.call_args_list] == [
        'neighbor 192.0.2.21 local-as 65049',
    ]

    run_cmd.reset_mock()
    daemon.bgp_neighbor_handler('BGP_NEIGHBOR', key, dict(peer_data, local_as_no_prepend='true'))
    assert [call.args[1][-1].strip() for call in run_cmd.call_args_list] == [
        'neighbor 192.0.2.21 local-as 65049 no-prepend replace-as',
    ]


@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command', return_value=True)
def test_evpn_mac_access_list_and_route_map_live_updates(run_cmd):
    from frrcfgd.frrcfgd import BGPConfigDaemon

    daemon = BGPConfigDaemon()
    handle = daemon.bgp_table_handler_common
    handle('MAC_ACCESS_LIST', 'EVPN-MACS', {'mac_addresses': ['02:00:00:00:00:01']})
    assert run_cmd.call_args.args[1][-1] == 'mac access-list EVPN-MACS seq 10 permit 02:00:00:00:00:01'
    handle('MAC_ACCESS_LIST', 'EVPN-MACS', {'mac_addresses': ['02:00:00:00:00:02']})
    assert run_cmd.call_args.args[1][3:] == [
        '-c', 'no mac access-list EVPN-MACS',
        '-c', 'mac access-list EVPN-MACS seq 10 permit 02:00:00:00:00:02',
    ]

    handle('ROUTE_MAP', 'EVPN-OUT|20', {
        'route_operation': 'permit', 'match_evpn_route_type': 'macip', 'match_mac_address': 'EVPN-MACS',
    })
    for statement in ('match evpn route-type macip', 'match mac address EVPN-MACS'):
        assert any(call.args[1][-1] == statement and call.args[3] == ['bgpd']
                   for call in run_cmd.call_args_list)

    handle('MAC_ACCESS_LIST', 'EVPN-MACS', None)
    assert run_cmd.call_args.args[1][-1] == 'no mac access-list EVPN-MACS'
    run_cmd.reset_mock()
    handle('MAC_ACCESS_LIST', 'EVPN-MACS', {'mac_addresses': ['any']})
    handle('ROUTE_MAP', 'EVPN-OUT|30', {'route_operation': 'permit', 'match_evpn_route_type': 'bogus'})
    run_cmd.assert_not_called()


def test_evpn_mac_policy_startup_template():
    from pathlib import Path
    from jinja2 import Environment, FileSystemLoader

    template_dir = Path(__file__).resolve().parents[1] / 'templates/bgpd'
    env = Environment(loader=FileSystemLoader(template_dir))
    template = env.get_template('bgpd.conf.db.j2')
    lines = [line.strip() for line in template.render(
        MAC_ACCESS_LIST={'EVPN-MACS': {'mac_addresses': ['02:00:00:00:00:01']}},
        ROUTE_MAP={
            ('EVPN-OUT', '10'): {'route_operation': 'permit', 'match_evpn_route_type': 'multicast'},
            ('EVPN-OUT', '20'): {
                'route_operation': 'permit', 'match_evpn_route_type': 'macip',
                'match_mac_address': 'EVPN-MACS',
            },
            ('EVPN-OUT', '30'): {'route_operation': 'deny'},
        },
    ).splitlines() if line.strip() and not line.startswith('!')]
    assert lines == [
        'mac access-list EVPN-MACS seq 10 permit 02:00:00:00:00:01',
        'route-map EVPN-OUT permit 10', 'match evpn route-type multicast',
        'route-map EVPN-OUT permit 20', 'match evpn route-type macip', 'match mac address EVPN-MACS',
        'route-map EVPN-OUT deny 30',
    ]


@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command', return_value=True)
def test_zebra_source_policy_live_updates(run_cmd):
    from frrcfgd.frrcfgd import BGPConfigDaemon, BgpdClientMgr

    daemon = BGPConfigDaemon()
    handle = daemon.bgp_table_handler_common
    handle('ROUTE_MAP', 'BGP-SRC|10', {'route_operation': 'permit', 'set_src': '192.0.2.1'})
    assert run_cmd.call_args.args[1][-1] == 'set src 192.0.2.1'
    assert run_cmd.call_args.args[3] == ['mgmtd']
    handle('ZEBRA_IP_PROTOCOL', 'ipv4|bgp', {'route_map': 'BGP-SRC'})
    assert run_cmd.call_args.args[1][-1] == 'ip protocol bgp route-map BGP-SRC'
    assert BgpdClientMgr.TABLE_DAEMON['ZEBRA_IP_PROTOCOL'] == ['mgmtd']
    assert BgpdClientMgr.TABLE_DAEMON['ROUTE_MAP'] == ['mgmtd', 'bgpd', 'ospfd']
    handle('ZEBRA_IP_PROTOCOL', 'ipv4|bgp', {'route_map': 'BGP-OTHER'})
    assert run_cmd.call_args.args[1][-1] == 'ip protocol bgp route-map BGP-OTHER'
    handle('ZEBRA_IP_PROTOCOL', 'ipv4|bgp', None)
    assert run_cmd.call_args.args[1][-1] == 'no ip protocol bgp'
    handle('ZEBRA_IP_PROTOCOL', 'ipv6|bgp', {'route_map': 'BGP-SRC-V6'})
    assert run_cmd.call_args.args[1][-1] == 'ipv6 protocol bgp route-map BGP-SRC-V6'
    handle('ROUTE_MAP', 'BGP-SRC|10', {'route_operation': 'permit'})
    assert run_cmd.call_args.args[1][-1] == 'no set src 192.0.2.1'
    run_cmd.reset_mock()
    handle('ROUTE_MAP', 'BGP-SRC|10', {'route_operation': 'permit', 'set_src': '2001:db8::1%eth0'})
    handle('ZEBRA_IP_PROTOCOL', 'ipv4|bgp', {'route_map': 'invalid name'})
    handle('ZEBRA_IP_PROTOCOL', 'ipv4|unknown', {'route_map': 'BGP-SRC'})
    run_cmd.assert_not_called()


@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command', return_value=True)
def test_set_src_only_update_targets_mgmtd(run_cmd):
    from frrcfgd.frrcfgd import BGPConfigDaemon

    handle = BGPConfigDaemon().bgp_table_handler_common
    handle('ROUTE_MAP', 'BGP-SRC|10', {'route_operation': 'permit', 'set_src': '192.0.2.1'})
    run_cmd.reset_mock()

    handle('ROUTE_MAP', 'BGP-SRC|10', {'route_operation': 'permit', 'set_src': '192.0.2.2'})

    run_cmd.assert_called_once_with(
        'ROUTE_MAP', ['vtysh', '-c', 'configure terminal', '-c', 'route-map BGP-SRC permit 10',
                      '-c', 'set src 192.0.2.2'], True, ['mgmtd'], False,
    )


@pytest.mark.parametrize(('family', 'cli_family', 'first', 'second'), [
    ('ipv4', 'ip', '192.0.2.1', '192.0.2.2'),
    ('ipv6', 'ipv6', '2001:db8::1', '2001:db8::2'),
])
@patch.dict('sys.modules', **mockmapping)
def test_live_zebra_policy_uses_mgmtd_socket(family, cli_family, first, second):
    from threading import Lock
    from unittest.mock import call
    from frrcfgd import frrcfgd

    client = frrcfgd.BgpdClientMgr.__new__(frrcfgd.BgpdClientMgr)
    client.lock = Lock()
    agent = frrcfgd.BGPConfigDaemon()
    handle = agent.bgp_table_handler_common
    route_map_key = 'BGP-SRC|10'
    protocol_key = family + '|bgp'
    agent.route_map['BGP-SRC'] = {'10': 'permit'}
    agent.table_data_cache['ROUTE_MAP&&' + route_map_key] = {
        'route_operation': 'permit', 'set_src': first,
    }
    agent.table_data_cache['ZEBRA_IP_PROTOCOL&&' + protocol_key] = {'route_map': 'BGP-SRC'}

    with patch.object(frrcfgd, 'bgpd_client', client), \
            patch.object(client, '_BgpdClientMgr__proc_command', return_value=(True, '')) as send:
        handle('ROUTE_MAP', route_map_key, {'route_operation': 'permit', 'set_src': second})
        handle('ZEBRA_IP_PROTOCOL', protocol_key, None)
        handle('ZEBRA_IP_PROTOCOL', protocol_key, {'route_map': 'BGP-SRC'})
        handle('ROUTE_MAP', route_map_key, {'route_operation': 'permit'})

    args = [('configure terminal', 'route-map BGP-SRC permit 10', 'set src ' + second, 'end'),
            ('configure terminal', 'no ' + cli_family + ' protocol bgp', 'end'),
            ('configure terminal', cli_family + ' protocol bgp route-map BGP-SRC', 'end'),
            ('configure terminal', 'route-map BGP-SRC permit 10', 'no set src ' + second, 'end')]
    assert send.call_args_list == [call(cmd, ['mgmtd']) for batch in args for cmd in batch]


@pytest.mark.parametrize(('family', 'cli_family', 'prefix', 'expected_daemons'), [
    ('ipv4', 'ip', '192.0.2.0/24', ['mgmtd', 'bgpd', 'ospfd', 'pimd']),
    ('ipv6', 'ipv6', '2001:db8::/64', ['mgmtd', 'bgpd', 'ospfd', 'pimd']),
])
@patch.dict('sys.modules', **mockmapping)
def test_live_prefix_list_uses_mgmtd_socket(family, cli_family, prefix, expected_daemons):
    from threading import Lock
    from unittest.mock import call
    from frrcfgd import frrcfgd

    client = frrcfgd.BgpdClientMgr.__new__(frrcfgd.BgpdClientMgr)
    client.lock = Lock()
    handle = frrcfgd.BGPConfigDaemon().bgp_table_handler_common
    key = f'ZEBRA-MATCH|10|{prefix}|exact'
    command = f'{cli_family} prefix-list ZEBRA-MATCH seq 10'

    with patch.object(frrcfgd, 'bgpd_client', client), \
            patch.object(client, '_BgpdClientMgr__proc_command', return_value=(True, '')) as send:
        handle('PREFIX_SET', 'ZEBRA-MATCH', {'mode': family})
        handle('PREFIX', key, {'action': 'permit'})
        handle('PREFIX', key, {'action': 'deny'})
        handle('PREFIX', key, None)

    assert send.call_args_list == [
        call(cmd, expected_daemons)
        for change in (f'{command} permit {prefix}', f'no {command} permit {prefix}',
                       f'{command} deny {prefix}', f'no {command} deny {prefix}')
        for cmd in ('configure terminal', change, 'end')
    ]


@patch.dict('sys.modules', **mockmapping)
def test_live_vrf_vni_uses_mgmtd_socket():
    from threading import Lock
    from unittest.mock import call
    from frrcfgd import frrcfgd

    client = frrcfgd.BgpdClientMgr.__new__(frrcfgd.BgpdClientMgr)
    client.lock = Lock()
    handle = frrcfgd.BGPConfigDaemon().vrf_handler

    with patch.object(frrcfgd, 'bgpd_client', client), \
            patch.object(client, '_BgpdClientMgr__proc_command', return_value=(True, '')) as send:
        handle('VRF', 'VrfTest', {'vni': '10490'})
        handle('VRF', 'VrfTest', None)

    assert send.call_args_list == [
        call(cmd, ['mgmtd'])
        for change in ('vni 10490', 'no vni 10490')
        for cmd in ('configure terminal', 'vrf VrfTest', change, 'end')
    ]


@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.syslog.syslog')
def test_failed_policy_command_logs_frr_reply(log):
    import syslog
    from threading import Lock
    from frrcfgd.frrcfgd import BgpdClientMgr

    client = BgpdClientMgr.__new__(BgpdClientMgr)
    client.lock = Lock()
    command = ['vtysh', '-c', 'configure terminal', '-c', 'route-map BGP-SRC permit 10',
               '-c', 'set src 192.0.2.2']
    reply = '% Configuration validation failed'
    with patch.object(client, '_BgpdClientMgr__proc_command', create=True,
                      side_effect=[(True, ''), (True, ''), (False, reply), (True, '')]):
        assert not client.run_vtysh_command('ROUTE_MAP', command, ['mgmtd'])

    log.assert_any_call(syslog.LOG_ERR, 'FRR rejected ROUTE_MAP policy command: ' + reply)


def test_evpn_raw_config_startup_template():
    import json
    from pathlib import Path
    from jinja2 import Environment, FileSystemLoader

    repo = Path(__file__).resolve().parents[3]
    with (repo / 'src/sonic-yang-models/tests/files/sample_config_db.json').open() as stream:
        config = json.load(stream)['SAMPLE_CONFIG_DB_EVPN']

    def deserialize(value):
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                if isinstance(key, str) and '|' in key:
                    key = tuple(key.split('|'))
                if isinstance(item, dict) and 'NULL' in item:
                    item = {field: val for field, val in item.items() if field != 'NULL'}
                result[key] = deserialize(item)
            return result
        if isinstance(value, list):
            return [deserialize(item) for item in value]
        return value

    config = deserialize(config)
    template_root = repo / 'src/sonic-frr-mgmt-framework/templates'
    directories = [str(template_root / name) for name in
                   ('frr', 'bgpd', 'ospfd', 'staticd', 'bfdd')]
    directories += [str(template_root), str(repo / 'dockers/docker-fpm-frr/frr')]
    env = Environment(loader=FileSystemLoader(directories), trim_blocks=True)
    env.filters['pfx_filter'] = lambda interfaces: []
    env.filters['ipv4'] = lambda value: False
    env.filters['ipv6'] = lambda value: False
    metadata = {'localhost': {
        'hostname': 'test', 'sub_role': 'FrontEnd',
        'switch_type': 'chassis-packet', 'type': 'Others', 'bgp_asn': '65001',
    }}
    rendered = env.get_template('frr.conf.j2').render(config, DEVICE_METADATA=metadata)
    lines = [line.strip() for line in rendered.splitlines() if line.strip()]

    vrf_start = lines.index('vrf Vrf_test')
    assert lines[vrf_start:vrf_start + 3] == ['vrf Vrf_test', 'vni 100', 'exit']
    evpn_start = max(index for index, line in enumerate(lines)
                     if line == 'address-family l2vpn evpn')
    evpn_end = lines.index('exit-address-family', evpn_start)
    assert lines[evpn_start:evpn_end + 1] == [
        'address-family l2vpn evpn',
        'advertise-all-vni',
        'advertise-svi-ip',
        'route-target import auto',
        'route-target export auto',
        'route-target both 65001:200',
        'vni 200',
        'rd 192.0.2.1:200',
        'route-target import 65001:100',
        'route-target export 65001:100',
        'route-target both 192.0.2.2:100',
        'advertise-default-gw',
        'exit-vni',
        'exit-address-family',
    ]


def test_unified_startup_renders_zebra_source_policy_and_numeric_prefix_ranges():
    from pathlib import Path
    from jinja2 import Environment, FileSystemLoader

    repo = Path(__file__).resolve().parents[3]
    root = Path(__file__).resolve().parents[1] / 'templates'
    directories = [str(path) for path in root.iterdir() if path.is_dir()]
    directories.append(str(repo / 'dockers/docker-fpm-frr/frr'))
    env = Environment(loader=FileSystemLoader(directories))
    env.filters['pfx_filter'] = lambda interfaces: []
    template = env.get_template('frr.conf.j2')
    rendered = template.render(
        DEVICE_METADATA={'localhost': {}},
        PREFIX_SET={'V4': {'mode': 'IPv4'}, 'V6': {'mode': 'IPv6'}},
        PREFIX={
            ('V4', '10', '10.0.0.0/8', '24..32'): {},
            ('V4', '20', '172.16.0.0/12', '12..24'): {},
            ('V6', '10', '2001:db8::/64', '128..128'): {},
            ('V6', '20', '2001:db8:0:1::/64', '96..120'): {},
            ('V6', '30', '2001:db8:0:2::/64', 'exact'): {},
        },
        ROUTE_MAP={
            ('BGP-SRC', '10'): {'route_operation': 'permit', 'set_src': '192.0.2.1'},
            ('BGP-SRC-V6', '10'): {'route_operation': 'permit', 'set_src': '2001:db8::1'},
        },
        ZEBRA_IP_PROTOCOL={
            ('ipv4', 'bgp'): {'route_map': 'BGP-SRC'},
            ('ipv6', 'bgp'): {'route_map': 'BGP-SRC-V6'},
        },
    )
    lines = [line.strip() for line in rendered.splitlines() if line.strip()]
    assert [line for line in lines if ' prefix-list ' in line] == [
        'ip prefix-list V4 seq 10 permit 10.0.0.0/8 ge 24',
        'ip prefix-list V4 seq 20 permit 172.16.0.0/12 le 24',
        'ipv6 prefix-list V6 seq 10 permit 2001:db8::/64 ge 128',
        'ipv6 prefix-list V6 seq 20 permit 2001:db8:0:1::/64 ge 96 le 120',
        'ipv6 prefix-list V6 seq 30 permit 2001:db8:0:2::/64',
    ]
    for name, source, af in [('BGP-SRC', '192.0.2.1', 'ip'), ('BGP-SRC-V6', '2001:db8::1', 'ipv6')]:
        statement = lines.index('route-map {} permit 10'.format(name))
        assert lines[statement + 1] == 'set src ' + source
        assert lines.index('{} protocol bgp route-map {}'.format(af, name)) > statement


@pytest.mark.parametrize('sequence', ['10|', ''])
@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command', return_value=True)
def test_prefix_set_and_prefix_in_same_handler_pass(run_cmd, sequence):
    """#371: A config-load batch must install both the set and its entries."""
    from frrcfgd.frrcfgd import BGPConfigDaemon

    daemon = BGPConfigDaemon()
    key = f'ZEBRA-MATCH|{sequence}192.0.2.0/24|24..32'
    removed = f'ZEBRA-MATCH|{sequence}198.51.100.0/24|exact'
    action = {'action': 'deny'}
    daemon.config_db.get_table.return_value = {tuple(key.split('|')): action}
    handle = daemon.bgp_table_handler_common

    # The pipelined CONFIG_DB writer used by `config load` can publish
    # PREFIX before PREFIX_SET; this order is not JSON member order.
    handle('PREFIX', key, {'action': 'permit'})
    assert 'PREFIX&&' + key not in daemon.table_data_cache
    handle('PREFIX', removed, {'action': 'permit'})
    handle('PREFIX', removed, None)
    run_cmd.assert_not_called()
    handle('PREFIX_SET', 'ZEBRA-MATCH', {'mode': 'ipv4'})

    cli_sequence = 'seq 10 ' if sequence else ''
    rule = f'{cli_sequence}deny 192.0.2.0/24 le 32'
    run_cmd.assert_called_once_with('PREFIX', [
        'vtysh', '-c', 'configure terminal', '-c', f'ip prefix-list ZEBRA-MATCH {rule}',
    ], True, ['mgmtd', 'bgpd', 'ospfd', 'pimd'])
    assert [str(entry) for entry in daemon.prefix_set_list['ZEBRA-MATCH']] == [rule]
    handle('PREFIX', key, action.copy())
    assert run_cmd.call_count == 1


@pytest.mark.parametrize(('family', 'cli_family', 'prefix', 'daemons'), [
    ('ipv4', 'ip', '192.0.2.0/24', ['mgmtd', 'bgpd', 'ospfd', 'pimd']),
    ('ipv6', 'ipv6', '2001:db8::/64', ['mgmtd', 'bgpd', 'ospfd', 'pimd']),
])
@pytest.mark.parametrize('action', [None, 'permit'])
@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command', return_value=True)
def test_numbered_prefix_change_uses_requested_sequence(run_cmd, action, family, cli_family, prefix, daemons):
    from frrcfgd.frrcfgd import BGPConfigDaemon
    from unittest.mock import call

    daemon = BGPConfigDaemon()
    first = ('ZEBRA-MATCH', '5', prefix, 'exact')
    second = ('ZEBRA-MATCH', '10', prefix, 'exact')
    daemon.config_db.get_table.return_value = {first: {'action': 'permit'}}
    handle = daemon.bgp_table_handler_common
    handle('PREFIX', '|'.join(first), {'action': 'permit'})
    handle('PREFIX_SET', 'ZEBRA-MATCH', {'mode': family})
    handle('PREFIX', '|'.join(second), {'action': 'deny'})
    run_cmd.reset_mock()

    handle('PREFIX', '|'.join(second), None if action is None else {'action': action})

    commands = [f'no {cli_family} prefix-list ZEBRA-MATCH seq 10 deny {prefix}']
    cache = [f'seq 5 permit {prefix}']
    if action is not None:
        commands.append(f'{cli_family} prefix-list ZEBRA-MATCH seq 10 permit {prefix}')
        cache.append(f'seq 10 permit {prefix}')
    assert run_cmd.call_args_list == [
        call('PREFIX', ['vtysh', '-c', 'configure terminal', '-c', command], True, daemons)
        for command in commands
    ]
    assert [str(entry) for entry in daemon.prefix_set_list['ZEBRA-MATCH']] == cache


@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command', return_value=True)
@patch('frrcfgd.frrcfgd.syslog.syslog')
def test_pending_prefix_releases_deleted_keys_and_logs_once(log, run_cmd):
    import syslog
    from unittest.mock import call
    from frrcfgd.frrcfgd import BGPConfigDaemon

    daemon = BGPConfigDaemon()
    handle = daemon.bgp_table_handler_common
    action = {'action': 'permit'}
    stale = 'V6|5|2001:db8::/64|exact'
    deleted = 'V6|10|2001:db8:0:1::/64|exact'
    fresh = 'V6|15|2001:db8:0:2::/64|exact'
    for key in (stale, stale, deleted):
        handle('PREFIX', key, action.copy())
    diagnostics = [event for event in log.call_args_list
                   if 'deferring PREFIX' in event.args[1]]
    assert diagnostics == [
        call(syslog.LOG_INFO, f'prefix-set V6 missing; deferring PREFIX {key}')
        for key in (stale, deleted)
    ]

    handle('PREFIX', deleted, None)
    assert list(daemon.pending_prefix_keys['V6']) == [stale.split('|', 1)[1]]
    handle('PREFIX_SET', 'V6', None)
    assert not daemon.pending_prefix_keys
    run_cmd.assert_not_called()

    handle('PREFIX', fresh, action.copy())
    daemon.config_db.get_table.return_value = {tuple(key.split('|')): action for key in (stale, fresh)}
    handle('PREFIX_SET', 'V6', {'mode': 'ipv6'})
    run_cmd.assert_called_once_with('PREFIX', [
        'vtysh', '-c', 'configure terminal', '-c', 'ipv6 prefix-list V6 seq 15 permit 2001:db8:0:2::/64',
    ], True, ['mgmtd', 'bgpd', 'ospfd', 'pimd'])
    assert not daemon.pending_prefix_keys


@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command', return_value=True)
def test_mixed_prefix_set_keeps_existing_load_behavior(run_cmd):
    from frrcfgd.frrcfgd import BGPConfigDaemon

    daemon = BGPConfigDaemon()
    legacy = ('V6', '2001:db8::/64', 'exact')
    numbered = ('V6', '5', '2001:db8:0:1::/64', 'exact')
    action = {'action': 'permit'}
    daemon.config_db.get_table.return_value = {legacy: action, numbered: action}
    handle = daemon.bgp_table_handler_common

    handle('PREFIX', '|'.join(legacy), action.copy())
    handle('PREFIX_SET', 'V6', {'mode': 'ipv6'})
    run_cmd.assert_not_called()
    handle('PREFIX', '|'.join(numbered), action.copy())

    rule = 'seq 5 permit 2001:db8:0:1::/64'
    run_cmd.assert_called_once_with('PREFIX', [
        'vtysh', '-c', 'configure terminal', '-c', f'ipv6 prefix-list V6 {rule}',
    ], True, ['mgmtd', 'bgpd', 'ospfd', 'pimd'])
    assert [str(entry) for entry in daemon.prefix_set_list['V6']] == [rule]


@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command', return_value=True)
def test_prefix_delete_then_add_is_programmed(run_cmd):
    """#371: Both replacement orders leave only the new range in the cache."""
    from frrcfgd.frrcfgd import BGPConfigDaemon

    old_key = 'ZEBRA-MATCH|2001:db8::/64|80..120'
    new_key = 'ZEBRA-MATCH|2001:db8::/64|70..100'
    for add_first in (False, True):
        daemon = BGPConfigDaemon()
        daemon.config_db.serialize_key.side_effect = (
            lambda key: '|'.join(key) if isinstance(key, tuple) else key)
        handle = daemon.bgp_table_handler_common
        handle('PREFIX_SET', 'ZEBRA-MATCH', {'mode': 'ipv6'})
        handle('PREFIX', old_key, {'action': 'permit'})

        run_cmd.reset_mock()
        if add_first:
            handle('PREFIX', new_key, {'action': 'permit'})
            handle('PREFIX', old_key, None)
        else:
            handle('PREFIX', old_key, None)
            handle('PREFIX', new_key, {'action': 'permit'})

        assert [str(prefix)
                for prefix in daemon.prefix_set_list['ZEBRA-MATCH']] == [
                    'permit 2001:db8::/64 ge 70 le 100'
                ]


@pytest.mark.parametrize('sequence', ['10|', ''])
@pytest.mark.parametrize(('family', 'cli_family', 'prefix', 'lower', 'upper', 'daemons'), [
    ('ipv4', 'ip', '192.0.2.0/24', 28, 32, ['mgmtd', 'bgpd', 'ospfd', 'pimd']),
    ('ipv6', 'ipv6', '2001:db8::/64', 120, 128, ['mgmtd', 'bgpd', 'ospfd', 'pimd']),
])
@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command', return_value=True)
def test_prefix_replacement_after_set_deleted_first(run_cmd, family, cli_family, prefix, lower, upper,
                                                     daemons, sequence):
    from frrcfgd.frrcfgd import BGPConfigDaemon

    daemon = BGPConfigDaemon()
    handle = daemon.bgp_table_handler_common
    old_key = f'S|{sequence}{prefix}|{lower}..{upper}'
    new_key = f'S|{sequence}{prefix}|{upper}..{upper}'

    handle('PREFIX_SET', 'S', {'mode': family})
    handle('PREFIX', old_key, {'action': 'permit'})
    handle('PREFIX_SET', 'S', None)
    handle('PREFIX', old_key, None)
    after_delete = dict(daemon.table_data_cache)
    handle('PREFIX_SET', 'S', {'mode': family})
    handle('PREFIX', new_key, {'action': 'permit'})
    handle('PREFIX', new_key, None)
    run_cmd.reset_mock()
    handle('PREFIX', old_key, {'action': 'permit'})

    cli_sequence = 'seq 10 ' if sequence else ''
    rule = f'{cli_sequence}permit {prefix} ge {lower}'
    run_cmd.assert_called_once_with('PREFIX', [
        'vtysh', '-c', 'configure terminal', '-c', f'{cli_family} prefix-list S {rule}',
    ], True, daemons)
    assert 'PREFIX&&' + old_key not in after_delete
    assert [str(entry) for entry in daemon.prefix_set_list['S']] == [rule]


@pytest.mark.parametrize(('family', 'cli_family', 'prefix'), [
    ('ipv4', 'ip', '192.0.2.0/24'),
    ('ipv6', 'ipv6', '2001:db8::/64'),
])
@pytest.mark.parametrize('rows_first', [False, True])
@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command', return_value=True)
def test_prefix_set_delete_removes_list_in_either_order(run_cmd, family, cli_family, prefix, rows_first):
    """#381: set-first and row-first deletion both remove the FRR list."""
    from unittest.mock import call
    from frrcfgd.frrcfgd import BGPConfigDaemon

    daemon = BGPConfigDaemon()
    handle = daemon.bgp_table_handler_common
    key = f'S|10|{prefix}|exact'
    other = f'S|20|{prefix}|24..32' if family == 'ipv4' else f'S|20|{prefix}|96..128'
    handle('PREFIX_SET', 'S', {'mode': family})
    handle('PREFIX', key, {'action': 'permit'})
    handle('PREFIX', other, {'action': 'deny'})
    run_cmd.reset_mock()

    if rows_first:
        handle('PREFIX', key, None)
        handle('PREFIX_SET', 'S', None)
    else:
        handle('PREFIX_SET', 'S', None)
        handle('PREFIX', key, None)
        handle('PREFIX', other, None)

    daemons = ['mgmtd', 'bgpd', 'ospfd', 'pimd']
    whole_list_delete = call('PREFIX', ['vtysh', '-c', 'configure terminal', '-c',
                                        f'no {cli_family} prefix-list S'], True, daemons)
    assert whole_list_delete in run_cmd.call_args_list
    assert run_cmd.call_args_list[-1] == whole_list_delete
    if not rows_first:
        assert run_cmd.call_count == 1
    assert 'S' not in daemon.prefix_set_list
    assert not any(key.startswith('PREFIX&&S|') for key in daemon.table_data_cache)


@pytest.mark.parametrize(('family', 'cli_family', 'prefix'), [
    ('ipv4', 'ip', '192.0.2.0/24'),
    ('ipv6', 'ipv6', '2001:db8::/64'),
])
@patch.dict('sys.modules', **mockmapping)
def test_loaded_prefix_list_update_delete_use_all_daemon_sockets(family, cli_family, prefix):
    """#381 item 4: updates/deletes apply to lists loaded at construction."""
    # 19c9a2e4c already covers this path; the round-2 daemon fix is in the
    # per-row expectations above and in the new set-delete socket test.
    from threading import Lock
    from unittest.mock import call
    from frrcfgd import frrcfgd

    client = frrcfgd.BgpdClientMgr.__new__(frrcfgd.BgpdClientMgr)
    client.lock = Lock()
    loaded = ('V6LOADED', '10', prefix, 'exact')
    with patch.object(frrcfgd, 'ExtConfigDBConnector') as connector:
        connector.return_value.get_entry.return_value = {}
        connector.return_value.get_table.side_effect = lambda table: {
            'PREFIX_SET': {'V6LOADED': {'mode': family}},
            'PREFIX': {loaded: {'action': 'permit'}},
        }.get(table, {})
        connector.return_value.get_table_data.return_value = {}
        # The constructor loads the list from CONFIG_DB after a bgp restart.
        daemon = frrcfgd.BGPConfigDaemon()
    handle = daemon.bgp_table_handler_common

    with patch.object(frrcfgd, 'bgpd_client', client), \
            patch.object(client, '_BgpdClientMgr__proc_command', return_value=(True, '')) as send:
        update = f'V6LOADED|10|{prefix}|exact'
        handle('PREFIX', update, {'action': 'deny'})
        handle('PREFIX', update, None)

    daemons = ['mgmtd', 'bgpd', 'ospfd', 'pimd']
    command = f'{cli_family} prefix-list V6LOADED seq 10'
    changes = [f'{command} deny {prefix}', f'no {command} permit {prefix}']
    assert send.call_args_list == [
        call(cmd, daemons)
        for change in changes
        for cmd in ('configure terminal', change, 'end')
    ]


@pytest.mark.parametrize(('family', 'cli_family'), [
    ('ipv4', 'ip'),
    ('ipv6', 'ipv6'),
])
@patch.dict('sys.modules', **mockmapping)
def test_live_prefix_set_delete_uses_all_prefix_daemons(family, cli_family):
    """#381 r2: set deletion must reach every daemon, not just bgpd."""
    from threading import Lock
    from unittest.mock import call
    from frrcfgd import frrcfgd

    client = frrcfgd.BgpdClientMgr.__new__(frrcfgd.BgpdClientMgr)
    client.lock = Lock()
    prefix = '192.0.2.0/24' if family == 'ipv4' else '2001:db8::/64'
    daemon = frrcfgd.BGPConfigDaemon()
    handle = daemon.bgp_table_handler_common
    key = f'R2|{prefix}|exact'

    with patch.object(frrcfgd, 'bgpd_client', client), \
            patch.object(client, '_BgpdClientMgr__proc_command', return_value=(True, '')) as send:
        handle('PREFIX_SET', 'R2', {'mode': family})
        handle('PREFIX', key, {'action': 'permit'})
        handle('PREFIX_SET', 'R2', None)

    daemons = ['mgmtd', 'bgpd', 'ospfd', 'pimd']
    assert send.call_args_list == [
        call(cmd, daemons)
        for change in (f'{cli_family} prefix-list R2 permit {prefix}',
                       f'no {cli_family} prefix-list R2')
        for cmd in ('configure terminal', change, 'end')
    ]


@pytest.mark.parametrize(('family', 'cli_family'), [
    ('ipv4', 'ip'),
    ('ipv6', 'ipv6'),
])
@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command', return_value=False)
@patch('frrcfgd.frrcfgd.syslog.syslog')
def test_prefix_set_delete_empty_skips_frr_and_cleans_cache(log, run_cmd, family, cli_family):
    """#381 r2: no FRR list remains after all rows are deleted."""
    import syslog
    from frrcfgd.frrcfgd import BGPConfigDaemon

    daemon = BGPConfigDaemon()
    handle = daemon.bgp_table_handler_common
    prefix = '192.0.2.0/24' if family == 'ipv4' else '2001:db8::/64'
    first = f'S|10|{prefix}|exact'
    second = f'S|20|{prefix}|exact'
    handle('PREFIX_SET', 'S', {'mode': family})
    handle('PREFIX', first, {'action': 'permit'})
    handle('PREFIX', second, {'action': 'deny'})
    handle('PREFIX', first, None)
    handle('PREFIX', second, None)
    assert list(daemon.prefix_set_list['S']) == []
    run_cmd.reset_mock()
    log.reset_mock()

    handle('PREFIX_SET', 'S', None)

    run_cmd.assert_not_called()
    assert 'S' not in daemon.prefix_set_list
    assert not any(key.startswith('PREFIX&&S|') for key in daemon.table_data_cache)
    assert not [event for event in log.call_args_list
                if event.args[0] == syslog.LOG_ERR]


@pytest.mark.parametrize(('family', 'cli_family', 'prefix'), [
    ('ipv4', 'ip', '192.0.2.0/24'),
    ('ipv6', 'ipv6', '2001:db8::/64'),
])
@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command', return_value=True)
def test_prefix_set_recreate_replays_only_surviving_rows(run_cmd, family, cli_family, prefix):
    """#381: recreation applies current rows, not rows deleted meanwhile."""
    from frrcfgd.frrcfgd import BGPConfigDaemon

    daemon = BGPConfigDaemon()
    daemon.config_db.serialize_key.side_effect = (
        lambda key: '|'.join(key) if isinstance(key, tuple) else key)
    rows = {}
    daemon.config_db.get_table.side_effect = (
        lambda table: rows.copy() if table == 'PREFIX' else {})
    handle = daemon.bgp_table_handler_common
    surviving = ('S', '10', prefix, 'exact')
    deleted = ('S', '20', prefix, 'exact')
    handle('PREFIX_SET', 'S', {'mode': family})
    for key in (surviving, deleted):
        rows[key] = {'action': 'permit'}
        handle('PREFIX', '|'.join(key), rows[key].copy())
    run_cmd.reset_mock()

    handle('PREFIX_SET', 'S', None)
    rows.pop(deleted)
    handle('PREFIX', '|'.join(deleted), None)
    handle('PREFIX_SET', 'S', {'mode': family})

    assert run_cmd.call_count == 2  # whole-list delete and one surviving row add
    add = run_cmd.call_args_list[-1].args[1][-1]
    assert add.startswith(f'{cli_family} prefix-list S seq 10 permit {prefix}')
    assert 'seq 20 ' not in add
    assert [str(entry) for entry in daemon.prefix_set_list['S']] == [
        'seq 10 permit ' + prefix
    ]


@pytest.mark.parametrize(('family', 'cli_family', 'prefix'), [
    ('ipv4', 'ip', '192.0.2.0/24'),
    ('ipv6', 'ipv6', '2001:db8::/64'),
])
@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command', side_effect=[False, True])
def test_prefix_set_recreate_replays_failed_row(run_cmd, family, cli_family, prefix):
    """#381 r3: rows which failed to reach FRR still replay on recreation."""
    from frrcfgd.frrcfgd import BGPConfigDaemon

    daemon = BGPConfigDaemon()
    daemon.config_db.serialize_key.side_effect = (
        lambda key: '|'.join(key) if isinstance(key, tuple) else key)
    rows = {}
    daemon.config_db.get_table.side_effect = (
        lambda table: rows.copy() if table == 'PREFIX' else {})
    handle = daemon.bgp_table_handler_common
    key = ('S', '10', prefix, 'exact')
    full_key = '|'.join(key)
    rows[key] = {'action': 'permit'}
    handle('PREFIX_SET', 'S', {'mode': family})
    handle('PREFIX', full_key, rows[key].copy())
    handle('PREFIX_SET', 'S', None)
    handle('PREFIX_SET', 'S', {'mode': family})

    command = f'{cli_family} prefix-list S seq 10 permit {prefix}'
    assert run_cmd.call_count == 2
    assert [call.args[1][-1] for call in run_cmd.call_args_list] == [command, command]
    assert 'S' in daemon.prefix_set_list
    assert len(daemon.prefix_set_list['S']) == 1


@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command', side_effect=[True, False])
@patch('frrcfgd.frrcfgd.syslog.syslog')
def test_prefix_set_delete_failure_is_logged_and_cache_retained(log, run_cmd):
    """#381: a failed FRR delete must not discard the installed list cache."""
    import syslog
    from frrcfgd.frrcfgd import BGPConfigDaemon

    daemon = BGPConfigDaemon()
    handle = daemon.bgp_table_handler_common
    key = 'S|10|192.0.2.0/24|exact'
    handle('PREFIX_SET', 'S', {'mode': 'ipv4'})
    handle('PREFIX', key, {'action': 'permit'})
    run_cmd.reset_mock()

    handle('PREFIX_SET', 'S', None)

    assert run_cmd.call_count == 1
    assert run_cmd.call_args.args[1][-1] == 'no ip prefix-list S'
    assert 'S' in daemon.prefix_set_list
    assert len(daemon.prefix_set_list['S']) == 1
    assert daemon.table_data_cache['PREFIX&&' + key] == {'action': 'permit'}
    log.assert_any_call(syslog.LOG_ERR, 'failed to delete prefix-set S from FRR')


@patch.dict('sys.modules', **mockmapping)
def test_vrf_vni_live_commands_go_to_mgmtd():
    """#360/#362: 'vrf <name> / vni <n>' is zebra config owned by mgmtd in
    this FRR. The zebra VTY answers 'Unknown command', so a live L3VNI mapping
    sent there never reached zebra. Every line must go to mgmtd."""
    from frrcfgd.frrcfgd import BgpdClientMgr
    assert BgpdClientMgr.TABLE_DAEMON['VRF'] == ['mgmtd']

    client = BgpdClientMgr.__new__(BgpdClientMgr)
    client.lock = MagicMock()
    sent = []
    client._BgpdClientMgr__proc_command = lambda cmd, daemons: (sent.append((cmd, daemons)) or (True, None))
    assert client.run_vtysh_command(
        'VRF', ['vtysh', '-c', 'configure terminal', '-c', 'vrf Vrf349', '-c', 'vni 19492'], None)
    assert sent == [
        ('configure terminal', ['mgmtd']),
        ('vrf Vrf349', ['mgmtd']),
        ('vni 19492', ['mgmtd']),
        ('end', ['mgmtd']),
    ]


@patch.dict('sys.modules', **mockmapping)
@patch('frrcfgd.frrcfgd.g_run_command', return_value=True)
def test_vrf_vni_handler_add_change_clear_delete(run_cmd):
    from frrcfgd.frrcfgd import BGPConfigDaemon
    daemon = BGPConfigDaemon()
    daemon.vrf_vni_map = {}

    def last_cmd():
        assert run_cmd.call_count == 1
        table, command = run_cmd.call_args.args[:2]
        run_cmd.reset_mock()
        assert table == 'VRF'
        return command[1:]

    base = ['-c', 'configure terminal', '-c', 'vrf Vrf349']
    daemon.vrf_handler('VRF', 'Vrf349', {'vni': '19492'})
    assert last_cmd() == base + ['-c', 'vni 19492']
    daemon.vrf_handler('VRF', 'Vrf349', {'vni': '19493'})
    assert last_cmd() == base + ['-c', 'vni 19493']
    # 'config vrf del_vrf_vni_map' writes vni 0.
    daemon.vrf_handler('VRF', 'Vrf349', {'vni': '0'})
    assert last_cmd() == base + ['-c', 'no vni 19493']
    daemon.vrf_handler('VRF', 'Vrf349', {'vni': '19492'})
    run_cmd.reset_mock()
    daemon.vrf_handler('VRF', 'Vrf349', {})
    assert last_cmd() == base + ['-c', 'no vni 19492']
    assert daemon.vrf_vni_map == {}
