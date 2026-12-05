"""docker-teamd must render its supervisord template without CONFIG_DB (#246).

docker-teamd-init.sh used ``sonic-cfggen -d``.  That makes every teamd
container start read and dump the whole CONFIG_DB, although
supervisord.conf.j2 and the included supervisord.conf.common.j2 use no DB
table: the only variables they read are the optional build-time ENABLE_ASAN /
asan_extra_options pair and the teamd_priority_base / teamd_wait_for defaults.

The test runs the real sonic-cfggen source against the real templates twice:
without any data (what the init script now does) and with -d backed by a
representative sample CONFIG_DB.  The renders must be byte-identical, so the
init script can drop -d without changing the generated file.

swsscommon and the sonic-config-engine helper modules are stubbed only for
import; no Redis, docker or build is involved.
"""
import copy
import importlib.machinery
import importlib.util
import shlex
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

# Import these before load_cfggen()'s mock.patch.dict(sys.modules, ...): the
# patch restores the module table on exit, and a dependency first imported
# inside the patch would be removed from sys.modules while sonic-cfggen still
# holds it, making Jinja load a second copy of its runtime sentinels.
import jinja2  # noqa: F401
import yaml  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
CFGGEN = ROOT / 'src' / 'sonic-config-engine' / 'sonic-cfggen'
INIT_SCRIPT = ROOT / 'dockers' / 'docker-teamd' / 'docker-teamd-init.sh'
TEMPLATE = ROOT / 'dockers' / 'docker-teamd' / 'supervisord.conf.j2'

# A CONFIG_DB big enough to contain every table this template could plausibly
# want to read. None of these keys may reach the rendered file.
SAMPLE_CONFIG = {
    'DEVICE_METADATA': {
        'localhost': {
            'hostname': 'sw2',
            'platform': 'x86_64-kamel_seastone_2-r0',
            'hwsku': 'SONIX',
            'mac': '00:11:22:33:44:55',
            'type': 'LeafRouter',
        },
    },
    'PORT': {
        'Ethernet0': {'admin_status': 'up', 'mtu': '9100', 'lanes': '0'},
        'Ethernet8': {'admin_status': 'up', 'mtu': '9100', 'lanes': '8'},
        'Ethernet9': {'admin_status': 'up', 'mtu': '9100', 'lanes': '9'},
        'Ethernet10': {'admin_status': 'up', 'mtu': '9100', 'lanes': '10'},
    },
    'PORTCHANNEL': {
        'PortChannel2': {'admin_status': 'up', 'mtu': '9100', 'min_links': '1'},
    },
    'PORTCHANNEL_MEMBER': {
        'PortChannel2|Ethernet8': {},
        'PortChannel2|Ethernet9': {},
        'PortChannel2|Ethernet10': {},
    },
    'FEATURE': {'teamd': {'state': 'enabled'}},
    'VLAN': {'Vlan100': {'vlanid': '100', 'mtu': '9100'}},
}


class _ConfigDBPipeConnector:
    """Only get_config() is used by sonic-cfggen -d."""

    sample = SAMPLE_CONFIG

    def __init__(self, *args, **kwargs):
        pass

    def connect(self, *args, **kwargs):
        pass

    def get_config(self):
        return copy.deepcopy(self.sample)


def _module(name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


def _stub(name, **attrs):
    return _module(name, **attrs)


def load_cfggen():
    """Import src/sonic-config-engine/sonic-cfggen with import-time stubs."""
    class ConfigDBConnector:
        serialize_key = staticmethod(lambda key: key)
        deserialize_key = staticmethod(lambda key: key)

    class SonicDBConfig:
        isInit = staticmethod(lambda: True)
        isGlobalInit = staticmethod(lambda: True)
        initialize = staticmethod(lambda: None)
        initializeGlobalConfig = staticmethod(lambda: None)

    class SonicYangCfgDbGenerator:
        pass

    swsscommon = _stub(
        'swsscommon',
        ConfigDBConnector=ConfigDBConnector,
        ConfigDBPipeConnector=_ConfigDBPipeConnector,
        SonicDBConfig=SonicDBConfig,
        isInterfaceNameValid=lambda name: True,
    )
    swsscommon_impl = _stub(
        'swsscommon.swsscommon',
        ConfigDBConnector=ConfigDBConnector,
        ConfigDBPipeConnector=_ConfigDBPipeConnector,
        SonicDBConfig=SonicDBConfig,
        isInterfaceNameValid=lambda name: True,
    )

    multi_asic = _stub(
        'sonic_py_common.multi_asic',
        get_asic_id_from_name=lambda name: 0,
        get_asic_device_id=lambda asic_id: None,
        is_multi_asic=lambda: False,
        get_asic_sub_role=lambda asic_id: None,
    )
    bgp = _stub('sonic_py_common.bgp', validate_asn=lambda asn: True)
    device_info = _stub(
        'sonic_py_common.device_info',
        get_platform=lambda: None,
        get_system_mac=lambda **kwargs: '00:11:22:33:44:55',
        is_smartswitch=lambda: False,
        VS_PLATFORM='vs',
    )
    sonic_py_common = _stub(
        'sonic_py_common',
        multi_asic=multi_asic,
        bgp=bgp,
        device_info=device_info,
    )

    stubs = {
        'swsscommon': swsscommon,
        'swsscommon.swsscommon': swsscommon_impl,
        'sonic_py_common': sonic_py_common,
        'sonic_py_common.multi_asic': multi_asic,
        'sonic_py_common.bgp': bgp,
        'sonic_py_common.device_info': device_info,
        'config_samples': _stub(
            'config_samples',
            generate_sample_config=lambda data, preset: data,
            get_available_config=lambda: [],
        ),
        'minigraph': _stub(
            'minigraph',
            minigraph_encoder=None,
            parse_device_desc_xml=lambda path: {},
            parse_asic_sub_role=lambda *args: None,
            parse_asic_switch_type=lambda *args: None,
            parse_hostname=lambda path: None,
        ),
        'minigraph_ext': _stub('minigraph_ext', parse_xml=lambda *args, **kwargs: {}),
        'portconfig': _stub(
            'portconfig',
            get_port_config=lambda *args, **kwargs: ({}, {}, {}),
            get_breakout_mode=lambda *args, **kwargs: None,
            get_system_port_config=lambda *args, **kwargs: {},
        ),
        'sonic_yang_cfg_generator': _stub(
            'sonic_yang_cfg_generator',
            SonicYangCfgDbGenerator=SonicYangCfgDbGenerator,
        ),
        'asic_sensors_config': _stub('asic_sensors_config', get_asic_sensors_config=lambda: {}),
        # sonic-cfggen imports netaddr at module scope; no filter is used by
        # this template, so an empty module is enough.
        'netaddr': _stub('netaddr', IPNetwork=None, AddrFormatError=ValueError),
    }

    with mock.patch.dict(sys.modules, stubs):
        loader = importlib.machinery.SourceFileLoader('sonic_cfggen_under_test', str(CFGGEN))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
    return module


class DockerTeamdInitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not CFGGEN.is_file():
            raise unittest.SkipTest(f'{CFGGEN.relative_to(ROOT)} is not checked out')
        cls.cfggen = load_cfggen()

    def render(self, tmp_path, extra_args=()):
        output = tmp_path / ('with-db.conf' if '-d' in extra_args else 'without-db.conf')
        argv = [str(CFGGEN), *extra_args, '-t', f'{TEMPLATE},{output}']
        with mock.patch.object(sys, 'argv', argv):
            self.cfggen.main()
        return output.read_bytes()

    def test_init_script_does_not_read_config_db(self):
        lines = [line for line in INIT_SCRIPT.read_text().splitlines()
                 if 'sonic-cfggen' in line]
        self.assertEqual(len(lines), 1, lines)
        argv = shlex.split(lines[0])
        self.assertIn('-t', argv)
        self.assertNotIn('-d', argv)

    def test_render_is_identical_with_and_without_config_db(self):
        import tempfile
        with tempfile.TemporaryDirectory(prefix='teamd-supervisord-') as tmp:
            tmp_path = Path(tmp)
            without_db = self.render(tmp_path)
            with_db = self.render(tmp_path, ('-d',))
        self.assertEqual(without_db, with_db)
        # The sample DB must not leak into the rendered file.
        text = without_db.decode()
        for value in ('sw2', 'SONIX', 'PortChannel2', 'Vlan100', 'Ethernet8'):
            self.assertNotIn(value, text)


if __name__ == '__main__':
    unittest.main()
