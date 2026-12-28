"""Check the sonic-utilities quilt series (src/sonic-utilities.patch).

slave.mk applies src/<module>.patch/series with quilt before building the
module's wheel, so a stale series breaks the image build hours in. This test
applies the series to the pinned src/sonic-utilities checkout (no build) and
checks the behaviour the patches add:

  - 0001: 'config ntp add' accepts a hostname for a server association, as
    sonic-ntp.yang (NTP_SERVER keyed on inet:host) allows (#129). The
    validator, utilities_common.cli.is_hostname(), is exercised here without
    importing sonic-utilities (that needs swsscommon).
  - 0005: 'config interface breakout' gives the new ports the mtu, fec and
    dhcp_rate_limit of the ports they replace (#197, #225, #252), except that
    a target mode generating rs (PAM4) keeps rs, 10G children never inherit
    rs, and 1G children never inherit an active fec. ConfigMgmtDPB's
    _inheritPortAttrs() is run here against a stub data tree.
  - 0007: warm/fast/express reboot lifecycle hooks (object / prepare / undo),
    --force, and the 10-lacp partner fast-rate check (#229). The patched hook
    runner, fast-reboot option parser/wiring, and 10-lacp hook are exercised
    via the patch's tests/reboot_hooks_test.py suite.
  - 0010-0012: CUJ-14 show commands no longer traceback or wait on hardware
    that is not present: BMP tables without a BMP config (#261), VOQ chassis
    commands without CHASSIS_APP_DB (#261), and muxcable vendor commands on a
    port without a Y-cable (#273).
  - 0013-0014: shared /tmp/cache permissions (#260), and a non-root
    "show system-health" that reads healthd's STATE_DB snapshot instead of
    running privileged checks. The image's healthd, tmpfiles setup, swss boot
    script and warm-boot finalizer are checked alongside these patches.
  - 0008: 'config interface breakout' treats a deleted port with no ASIC OID
    as already deleted only once orchagent cleared its STATE_DB
    create_status, and verifies after the add that every new port has an ASIC
    OID or STATE_DB create_status=failed, failing with the refused ports
    named (#234, #236). That failure sets BREAKOUT_CFG to the target mode and
    still exits non-zero, so a corrective breakout can delete the rows that
    were written. ConfigMgmtDPB's verification methods and the patched
    'config interface breakout' command are run here against mock DBs.
  - 0009: db_migrator populates the missing BREAKOUT_CFG rows for ports that
    exist in PORT, deriving each parent's mode from the PORT rows already
    there: for every mode platform.json offers, portconfig.BreakoutCfg
    generates the children and their names, lanes and speeds are compared
    with PORT. The PORT keys whose lanes fall inside the parent's lane list
    must be exactly the generated children, same names/lanes/speeds and no
    extras; a layout using only part of the parent's lanes is not a match.
    Exactly one match writes the row; none or several leave it alone with a
    warning naming the port, so a saved or upgraded config can run 'config
    interface breakout' without seeding the rows by hand or re-laying ports
    from hwsku.json (#165, #103). migrate_breakout_cfg() runs here against a
    mock CONFIG_DB with a stub BreakoutCfg: it adds only the unique matches,
    keeps existing rows, warns and adds nothing for no/several matches
    (including the one-lane-group mode plus an extra port on the parent's
    remaining lanes), skips ports missing from platform.json, is idempotent,
    and is a no-op without platform.json.

Needs git. Run with: python3 -m pytest tests/test_sonic_utilities_patch.py
"""
import ast
import importlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import syslog
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
PATCH_DIR = ROOT / 'src/sonic-utilities.patch'
SUBMODULE = ROOT / 'src/sonic-utilities'


def run(cmd, cwd, **kwargs):
    return subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, check=True, **kwargs)


class SonicUtilitiesPatchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which('git'):
            raise unittest.SkipTest('git not found')
        if not (SUBMODULE / 'setup.py').is_file():
            raise unittest.SkipTest(
                f'{SUBMODULE.relative_to(ROOT)} is not checked out '
                '(scripts/run-fork-unit-tests.sh initialises it)')
        cls.series = [line.strip() for line in (PATCH_DIR / 'series').read_text().splitlines()
                      if line.strip() and not line.startswith('#')]
        # The files each patch touches, from its 'diff --git a/X b/X' headers.
        cls.touched = {}
        for name in cls.series:
            cls.touched[name] = re.findall(r'^diff --git a/(\S+) b/\1$', (PATCH_DIR / name).read_text(),
                                           re.MULTILINE)
        # Export the pinned versions of the touched files and apply the whole
        # series to them, like slave.mk's 'quilt push -a' does in the build.
        cls.tmp = Path(tempfile.mkdtemp(prefix='sonic-utilities-patch-'))
        for files in cls.touched.values():
            for f in files:
                # A file a patch creates has no pinned version to export.
                if subprocess.run(['git', 'cat-file', '-e', f'HEAD:{f}'], cwd=SUBMODULE,
                                  capture_output=True).returncode != 0:
                    continue
                target = cls.tmp / f
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(run(['git', 'show', f'HEAD:{f}'], SUBMODULE).stdout)
        for name in cls.series:
            run(['git', 'apply', '--whitespace=nowarn', str(PATCH_DIR / name)], cls.tmp)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_series_matches_directory(self):
        self.assertTrue(self.series, 'series is empty')
        patches = sorted(p.name for p in PATCH_DIR.glob('*.patch'))
        self.assertEqual(sorted(self.series), patches, 'series and *.patch files differ')
        for name in self.series:
            self.assertTrue(self.touched[name], f'{name} has no diff headers')

    def test_series_applies_to_pinned_submodule(self):
        # The direct check against the whole pinned tree, independent of the
        # export above. Apply the patches in series order with patch(1) and
        # no fuzz, as quilt does in the build: a patch may rely on context an
        # earlier one added, and 'git apply' accepts hunks quilt refuses.
        if not shutil.which('patch'):
            self.skipTest('patch not found')
        tree = Path(tempfile.mkdtemp(prefix='sonic-utilities-tree-'))
        try:
            archive = subprocess.run(['git', 'archive', 'HEAD'], cwd=SUBMODULE,
                                     capture_output=True, check=True).stdout
            subprocess.run(['tar', '-x', '-C', str(tree)], input=archive, check=True)
            for name in self.series:
                with self.subTest(patch=name):
                    run(['patch', '-p1', '--fuzz=0', '--forward', '--batch', '--silent',
                         '--no-backup-if-mismatch', '-i', str(PATCH_DIR / name)], tree)
            for rel in ('scripts/reboot_hooks_helper', 'scripts/reboot-hooks.d/10-lacp'):
                mode = stat.S_IMODE(os.stat(tree / rel).st_mode)
                self.assertTrue(mode & stat.S_IXUSR, f'{rel} is not executable (mode {oct(mode)})')
        finally:
            shutil.rmtree(tree, ignore_errors=True)

    def patched(self, path):
        return (self.tmp / path).read_text()

    def extract_function(self, path, name, undecorated=False):
        """Compile one top-level function of a patched file, without importing it."""
        module = ast.parse(self.patched(path))
        nodes = [n for n in module.body if isinstance(n, ast.FunctionDef) and n.name == name]
        self.assertEqual(len(nodes), 1, f'{name} not found once in {path}')
        node = nodes[0]
        if undecorated:
            # click decorators would need the whole command tree to execute.
            node.decorator_list = []
        namespace = {}
        exec(compile(ast.Module(body=[node], type_ignores=[]), path, 'exec'), namespace)
        return namespace[name]

    def extract_method(self, path, cls, name):
        """Compile one method of a class in a patched file, without importing it."""
        module = ast.parse(self.patched(path))
        classes = [n for n in module.body if isinstance(n, ast.ClassDef) and n.name == cls]
        self.assertEqual(len(classes), 1, f'{cls} not found once in {path}')
        nodes = [n for n in classes[0].body if isinstance(n, ast.FunctionDef) and n.name == name]
        self.assertEqual(len(nodes), 1, f'{cls}.{name} not found once in {path}')
        namespace = {}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), path, 'exec'), namespace)
        return namespace[name]

    def test_breakout_inherits_before_deleting(self):
        main = self.patched('config/config_mgmt.py')
        start = main.index('    def breakOutPort(')
        body = main[start:main.index('\n    def ', start + 1)]
        self.assertLess(body.index('self._inheritPortAttrs('), body.index('self._deletePorts('))
        self.assertIn('config_dpb_inherit_test.py',
                      ' '.join(self.touched['0005-config-interface-breakout-new-ports-inherit-mtu-and-fec.patch']))

    def test_inherit_port_attrs(self):
        inherit = self.extract_method('config/config_mgmt.py', 'ConfigMgmtDPB', '_inheritPortAttrs')

        class Dpb:
            def __init__(self, ports):
                self.sy = type('Sy', (), {'getData': lambda _: {'PORT': ports}})()

            def sysLog(self, **kwargs):
                pass

        def run(old, new, delPorts=None):
            portJson = {'PORT': new}
            out = inherit(Dpb(old), delPorts=delPorts or list(old), portJson=portJson)
            self.assertEqual(portJson, {'PORT': new}, 'portJson was modified in place')
            return out['PORT']

        # 1x100G -> 4x25G: the children get the parent's mtu, fec and dhcp rate
        children = {f'Ethernet{i}': {'lanes': str(65 + i), 'speed': '25000'} for i in range(4)}
        out = run({'Ethernet0': {'lanes': '65,66,67,68', 'mtu': '9216', 'fec': 'rs',
                                 'dhcp_rate_limit': '150'}}, children)
        self.assertEqual({(e['mtu'], e['fec'], e['dhcp_rate_limit']) for e in out.values()},
                         {('9216', 'rs', '150')})
        self.assertEqual(sorted(out), sorted(children))
        # 4x25G -> 1x100G: the first old port in lane order with a rate wins
        old = {'Ethernet3': {'lanes': '68', 'dhcp_rate_limit': '500'},
               'Ethernet2': {'lanes': '67', 'dhcp_rate_limit': '300'},
               'Ethernet1': {'lanes': '66'}, 'Ethernet0': {'lanes': '65', 'dhcp_rate_limit': '100'}}
        out = run(old, {'Ethernet0': {'lanes': '65,66,67,68', 'speed': '100000'}})
        self.assertEqual(out['Ethernet0']['dhcp_rate_limit'], '100')
        # other per-port user fields stay on the new ports' own config
        out = run({'Ethernet0': {'lanes': '65,66,67,68', 'admin_status': 'up',
                                 'description': 'uplink', 'autoneg': 'on',
                                 'adv_speeds': 'all', 'dhcp_rate_limit': '150'}}, children)
        for entry in out.values():
            self.assertEqual(entry['dhcp_rate_limit'], '150')
            for field in ('admin_status', 'description', 'autoneg', 'adv_speeds'):
                self.assertNotIn(field, entry)
        # 4x25G -> 1x100G: highest mtu, first active fec in lane order
        old = {'Ethernet3': {'lanes': '68', 'fec': 'fc'}, 'Ethernet2': {'lanes': '67', 'fec': 'rs', 'mtu': '1500'},
               'Ethernet1': {'lanes': '66', 'mtu': 9216}, 'Ethernet0': {'lanes': '65', 'fec': 'none'}}
        out = run(old, {'Ethernet0': {'lanes': '65,66,67,68', 'speed': '100000'}})
        self.assertEqual(out['Ethernet0'], {'lanes': '65,66,67,68', 'speed': '100000', 'mtu': '9216', 'fec': 'rs'})
        # nothing set: no mtu, fec none
        out = run({'Ethernet0': {'lanes': '65,66,67,68'}}, children)
        self.assertEqual({tuple(sorted(e)) for e in out.values()}, {('fec', 'lanes', 'speed')})
        self.assertEqual({e['fec'] for e in out.values()}, {'none'})
        # 400G -> 4x100G (Silverstone-X, 50G PAM4 lanes): platform rs stays without an active fec
        pam4 = {f'Ethernet{i}': {'lanes': f'{i + 1},{i + 2}', 'speed': '100000', 'fec': 'rs'} for i in range(0, 8, 2)}
        out = run({'Ethernet0': {'lanes': '1,2,3,4,5,6,7,8', 'fec': 'none', 'mtu': '9100'}}, pam4)
        self.assertEqual({(e['mtu'], e['fec']) for e in out.values()}, {('9100', 'rs')})
        # PAM4 target with an old fc keeps the generated rs, not fc
        out = run({'Ethernet0': {'lanes': '1,2,3,4,5,6,7,8', 'fec': 'fc', 'mtu': '9216'}}, pam4)
        self.assertEqual({(e['mtu'], e['fec']) for e in out.values()}, {('9216', 'rs')})
        # non-PAM4 target with an old rs inherits rs
        out = run({'Ethernet8': {'lanes': '73,74,75,76', 'fec': 'rs', 'mtu': '9000'}},
                  {f'Ethernet{i}': {'lanes': str(i), 'speed': '25000'} for i in range(8, 12)})
        self.assertEqual({(e['mtu'], e['fec']) for e in out.values()}, {('9000', 'rs')})
        # no active old fec keeps the generated value
        out = run({'Ethernet0': {'lanes': '1,2,3,4,5,6,7,8', 'fec': 'none'}}, pam4)
        self.assertEqual({e['fec'] for e in out.values()}, {'rs'})
        # 400G-rs -> 4x10G (Silverstone-X 4x10G[25G](4), #225): 10G never inherits rs
        ten_g = {f'Ethernet{i}': {'lanes': str(217 + i), 'speed': '10000'} for i in range(4)}
        out = run({'Ethernet0': {'lanes': '217,218,219,220,221,222,223,224',
                                 'speed': '400000', 'mtu': '9100', 'fec': 'rs'}}, ten_g)
        self.assertEqual({(e['mtu'], e['fec'], e['speed']) for e in out.values()},
                         {('9100', 'none', '10000')})
        # 100G-rs -> 4x10G: 10G never inherits rs, keeps mtu
        out = run({'Ethernet8': {'lanes': '73,74,75,76', 'speed': '100000',
                                 'mtu': '9216', 'fec': 'rs'}},
                  {f'Ethernet{i}': {'lanes': str(65 + i), 'speed': '10000'} for i in range(8, 12)})
        self.assertEqual({(e['mtu'], e['fec'], e['speed']) for e in out.values()},
                         {('9216', 'none', '10000')})
        # 400G-rs -> 4x10G with a platform default fec keeps that platform default
        ten_g_fc = {f'Ethernet{i}': {'lanes': str(217 + i), 'speed': '10000', 'fec': 'fc'}
                    for i in range(4)}
        out = run({'Ethernet0': {'lanes': '217,218,219,220,221,222,223,224',
                                 'speed': '400000', 'mtu': '9100', 'fec': 'rs'}}, ten_g_fc)
        self.assertEqual({(e['mtu'], e['fec']) for e in out.values()}, {('9100', 'fc')})
        # 100G-fc -> 4x10G: 10G still accepts Clause 74 fc
        out = run({'Ethernet8': {'lanes': '73,74,75,76', 'speed': '100000',
                                 'mtu': '9216', 'fec': 'fc'}},
                  {f'Ethernet{i}': {'lanes': str(65 + i), 'speed': '10000'} for i in range(8, 12)})
        self.assertEqual({(e['mtu'], e['fec']) for e in out.values()}, {('9216', 'fc')})
        # 1G children never inherit rs or fc
        one_g = {f'Ethernet{i}': {'lanes': str(73 + i), 'speed': '1000'} for i in range(4)}
        for old_fec in ('rs', 'fc'):
            out = run({'Ethernet0': {'lanes': '73,74,75,76', 'speed': '100000',
                                     'mtu': '9000', 'fec': old_fec}}, one_g)
            self.assertEqual({(e['mtu'], e['fec']) for e in out.values()}, {('9000', 'none')})

    def test_breakout_verifies_after_adding_ports(self):
        main = self.patched('config/config_mgmt.py')
        start = main.index('    def breakOutPort(')
        body = main[start:main.index('\n    def ', start + 1)]
        added = body.index('self.writeConfigDB(addConfigtoLoad)')
        verified = body.index('self._verifyAddedPortsInAsicDb(')
        self.assertLess(added, verified, 'added ports are verified only after they are written')
        patch_name = '0008-config-interface-breakout-verify-ports-in-asic-db.patch'
        self.assertIn(patch_name, self.touched)
        self.assertIn('tests/config_dpb_asicdb_test.py', self.touched[patch_name])

    def test_deleted_port_without_oid_is_already_deleted(self):
        check = self.extract_method('config/config_mgmt.py', 'ConfigMgmtDPB',
                                    '_checkNoPortsInAsicDb')

        class Db:
            ASIC_DB = 'ASIC_DB'
            STATE_DB = 'STATE_DB'

            def __init__(self, keys=(), createStatus=None):
                self.keys = set(keys)
                self.createStatus = dict(createStatus or {})
                self.connected = []

            def connect(self, db, retry_on=True):
                self.connected.append(db)

            def exists(self, db, key):
                return key in self.keys

            def get(self, db, key, field):
                return self.createStatus.get((key, field))

        class Dpb:
            oidKey = 'ASIC_STATE:SAI_OBJECT_TYPE_PORT:oid:0x'

            def sysLog(self, *args, **kwargs):
                pass

            def _checkKeyinAsicDB(self, key, db):
                return db.exists(db.ASIC_DB, key)

        dpb = Dpb()
        # Neither port has an OID: both are already deleted, no KeyError.
        self.assertTrue(check(dpb, Db(), ['Ethernet0', 'Ethernet2'], {}))
        key = dpb.oidKey + '1'
        self.assertFalse(check(dpb, Db([key]), ['Ethernet0'], {'Ethernet0': '1'}))
        # Ethernet0 has no OID (skipped), Ethernet2 is still present.
        self.assertFalse(check(dpb, Db([dpb.oidKey + '2']), ['Ethernet0', 'Ethernet2'],
                               {'Ethernet2': '2'}))
        # A refused port has no OID but still carries create_status=failed:
        # orchagent has not processed its DEL yet, so it is not deleted.
        status = ('PORT_TABLE|Ethernet0', 'create_status')
        db = Db(createStatus={status: 'failed'})
        self.assertFalse(check(dpb, db, ['Ethernet0'], {}))
        del db.createStatus[status]
        self.assertTrue(check(dpb, db, ['Ethernet0'], {}))

    def test_refused_parent_reused_as_added_port(self):
        # The corrective-breakout sequence from the review: a deleted, refused
        # port (no ASIC OID, create_status=failed) is reused as an added port.
        checkDel = self.extract_method('config/config_mgmt.py', 'ConfigMgmtDPB',
                                       '_checkNoPortsInAsicDb')
        checkAdd = self.extract_method('config/config_mgmt.py', 'ConfigMgmtDPB',
                                       '_checkAddedPortsInAsicDb')

        class Db:
            ASIC_DB = 'ASIC_DB'
            STATE_DB = 'STATE_DB'

            def __init__(self, createStatus=None):
                self.createStatus = dict(createStatus or {})

            def connect(self, db, retry_on=True):
                pass

            def exists(self, db, key):
                return False

            def get(self, db, key, field):
                return self.createStatus.get((key, field))

        class Dpb:
            oidKey = 'ASIC_STATE:SAI_OBJECT_TYPE_PORT:oid:0x'

            def sysLog(self, *args, **kwargs):
                pass

            def _checkKeyinAsicDB(self, key, db):
                return db.exists(db.ASIC_DB, key)

        dpb = Dpb()
        status = ('PORT_TABLE|Ethernet0', 'create_status')
        db = Db(createStatus={status: 'failed'})
        # Delete phase: no OID, but the stale status means the DEL is not done.
        self.assertFalse(checkDel(dpb, db, ['Ethernet0'], {}))
        # orchagent processed the DEL and cleared the status.
        del db.createStatus[status]
        self.assertTrue(checkDel(dpb, db, ['Ethernet0'], {}))
        # Add phase: the reused name must be pending, not refused.
        done, failed, pending = checkAdd(dpb, db, ['Ethernet0'], {})
        self.assertFalse(done)
        self.assertEqual(failed, [])
        self.assertEqual(pending, ['Ethernet0'])
        # The new Ethernet0 gets its OID one poll later.
        done, failed, pending = checkAdd(dpb, db, ['Ethernet0'], {'Ethernet0': '1'})
        self.assertTrue(done)
        self.assertEqual(failed, [])

    def test_added_ports_wait_for_oid_or_refusal(self):
        check = self.extract_method('config/config_mgmt.py', 'ConfigMgmtDPB',
                                    '_checkAddedPortsInAsicDb')
        verify = self.extract_method('config/config_mgmt.py', 'ConfigMgmtDPB',
                                     '_verifyAddedPortsInAsicDb')

        class Db:
            ASIC_DB = 'ASIC_DB'
            STATE_DB = 'STATE_DB'

            def __init__(self, refused=()):
                self.refused = set(refused)
                self.connected = []

            def connect(self, db, retry_on=True):
                self.connected.append(db)

            def get(self, db, key, field):
                port = key.split('|', 1)[1]
                if field == 'create_status' and port in self.refused:
                    return 'failed'
                return None

        class PortUtil:
            def __init__(self, maps):
                self.maps = list(maps)

            def get_interface_oid_map(self, db):
                if len(self.maps) > 1:
                    return self.maps.pop(0)
                return self.maps[0]

        class Dpb:
            def sysLog(self, *args, **kwargs):
                pass

        dpb = Dpb()
        dpb._checkAddedPortsInAsicDb = lambda db, ports, portMap: check(
            dpb, db, ports, portMap)
        sleeps = []

        class PortsNotCreatedInAsicDb(Exception):
            pass

        verify.__globals__.update({
            'syslog': syslog,
            'tsleep': lambda seconds: sleeps.append(seconds),
            'PortsNotCreatedInAsicDb': PortsNotCreatedInAsicDb,
        })
        db = Db(refused=['Ethernet2'])

        # An OID settles a port; failed settles a refused one.
        done, failed, pending = check(dpb, db, ['Ethernet0', 'Ethernet2'],
                                      {'Ethernet0': '1'})
        self.assertTrue(done)
        self.assertEqual(failed, ['Ethernet2'])
        self.assertEqual(pending, [])

        # Ethernet0 gets its OID on the second poll, Ethernet2 is refused.
        # The wait ends then, and the error names only the refused port.
        verify.__globals__['port_util'] = PortUtil(
            [({}, {}), ({'Ethernet0': '1'}, {})])
        with self.assertRaises(Exception) as error:
            verify(dpb, db, ['Ethernet0', 'Ethernet2'], 30)
        message = str(error.exception)
        self.assertIn('Ethernet2', message)
        self.assertIn('create_status=failed', message)
        self.assertNotIn('Ethernet0', message)
        self.assertEqual(sleeps, [1])

        # Bounded wait: at the timeout both the missing and refused ports
        # are named.
        sleeps.clear()
        verify.__globals__['port_util'] = PortUtil([({}, {})])
        with self.assertRaises(Exception) as error:
            verify(dpb, db, ['Ethernet0', 'Ethernet2'], 2)
        message = str(error.exception)
        self.assertIn('Ethernet0', message)
        self.assertIn('no ASIC OID or create_status', message)
        self.assertIn('Ethernet2', message)
        self.assertIn('create_status=failed', message)
        self.assertEqual(sleeps, [1, 1])

    def test_add_failure_sets_breakout_cfg_and_exits_nonzero(self):
        # A refused add must be a distinct error after the target PORT rows
        # were written, so the CLI can point BREAKOUT_CFG at them and still
        # fail naming the refused ports (#236).
        mgmt = self.patched('config/config_mgmt.py')
        self.assertIn('class PortsNotCreatedInAsicDb(Exception):', mgmt)
        self.assertIn('raise PortsNotCreatedInAsicDb(msg)', mgmt)
        start = mgmt.index('    def breakOutPort(')
        body = mgmt[start:mgmt.index('\n    def ', start + 1)]
        self.assertIn('except PortsNotCreatedInAsicDb as e:', body)
        self.assertLess(body.index('self.writeConfigDB(addConfigtoLoad)'),
                        body.index('except PortsNotCreatedInAsicDb as e:'))

        breakout = self.extract_function('config/main.py', 'breakout', undecorated=True)
        (self.tmp / 'platform.json').write_text('{}')
        setEntries = []
        messages = []

        class ConfigDb:
            def get_table(self, name):
                return {'Ethernet0': {'brkout_mode': '2x50G'}}

            def get_keys(self, name):
                return ['Ethernet0']

            def set_entry(self, table, key, entry):
                setEntries.append((table, key, entry))

        cfgdb = ConfigDb()

        class Click:
            class Abort(Exception):
                pass

            @staticmethod
            def echo(*args, **kwargs):
                pass

            @staticmethod
            def secho(*args, **kwargs):
                messages.append(args[0] if args else '')

        class Ctx:
            obj = {'config_db': object()}

        class PortFile:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def write(self, text):
                pass

        class DeviceInfo:
            @staticmethod
            def get_path_to_port_config_file():
                return str(self.tmp / 'platform.json')

        class PortsNotCreatedInAsicDb(Exception):
            pass

        def get_child_ports(interface, mode, cfg):
            speed = '100000' if mode == '1x100G' else '50000'
            return {'Ethernet0': {'speed': speed}}

        def refused_breakout_Ports(*args, **kwargs):
            raise PortsNotCreatedInAsicDb(
                'Ports not created in ASIC DB after 60 secs, refused by the SAI '
                '(create_status=failed): Ethernet0')

        breakout.__globals__.update({
            'click': Click,
            'device_info': DeviceInfo,
            'json': json,
            'os': os,
            'sys': sys,
            'open': lambda *a, **k: PortFile(),
            'ValidatedConfigDBConnector': lambda conn: cfgdb,
            '_validate_interface_mode': lambda *a, **k: True,
            'get_child_ports': get_child_ports,
            'interface_name_is_valid': lambda *a, **k: True,
            'load_ConfigMgmt': lambda verbose: object(),
            'breakout_warnUser_extraTables': lambda *a, **k: None,
            'breakout_Ports': refused_breakout_Ports,
            'PortsNotCreatedInAsicDb': PortsNotCreatedInAsicDb,
        })

        with self.assertRaises(SystemExit) as exit:
            breakout(Ctx(), 'Ethernet0', '1x100G', False, False, False)
        self.assertEqual(exit.exception.code, 1, 'the refused breakout exited 0')
        self.assertIn(('BREAKOUT_CFG', 'Ethernet0', {'brkout_mode': '1x100G'}),
                      setEntries)
        self.assertTrue(any('Ethernet0' in m and 'refused' in m for m in messages),
                        messages)

    def test_questone2_transceiver_mapping(self):
        platform_name = 'x86_64-cel_questone_2-r0'
        device_dir = ROOT / 'device/celestica' / platform_name
        modules_dir = ROOT / 'platform/broadcom/sonic-platform-modules-cel/questone2'
        parser_path = ROOT / 'src/sonic-config-engine/portconfig.py'
        parser = next(node for node in ast.parse(parser_path.read_text()).body
                      if isinstance(node, ast.FunctionDef) and node.name == 'parse_port_config_file')
        namespace = {}
        exec(compile(ast.Module(body=[parser], type_ignores=[]), str(parser_path), 'exec'), namespace)
        parse_ports = namespace['parse_port_config_file']

        migrator = self.extract_method('scripts/db_migrator.py', 'DBMigrator',
                                       'migrate_questone2_transceiver_indexes')
        common_ops = self.extract_method('scripts/db_migrator.py', 'DBMigrator', 'common_migration_ops')
        self.assertIn('migrate_questone2_transceiver_indexes', common_ops.__code__.co_names)
        helper = Mock(platform=platform_name, hwsku='Questone_2')
        migrator.__globals__.update(
            os=os, parse_port_config_file=parse_ports, log=Mock(),
            device_info=types.SimpleNamespace(get_path_to_platform_dir=lambda: str(device_dir)),
        )

        # Stub platform base and hardware reads. Exercise the actual chassis
        # and SFP implementations, including cage names and EEPROM paths.
        stubs = {
            'sonic_platform_base.chassis_base': types.SimpleNamespace(ChassisBase=object),
            'sonic_platform_base.platform_base': types.SimpleNamespace(PlatformBase=object),
            'sonic_platform_base.sfp_base': types.SimpleNamespace(SfpBase=object),
            'sonic_platform_base.sonic_xcvr.sfp_optoe_base': types.SimpleNamespace(SfpOptoeBase=object),
            'sonic_platform_base.sonic_sfp.sfputilhelper': types.SimpleNamespace(SfpUtilHelper=object),
            'sonic_platform.helper': types.SimpleNamespace(APIHelper=lambda: helper),
        }
        with patch.dict(sys.modules, stubs), patch.object(sys, 'path', [str(modules_dir), *sys.path]):
            chassis_module = importlib.import_module('sonic_platform.chassis')
            chassis = chassis_module.Chassis.__new__(chassis_module.Chassis)
            chassis.sfp_module_initialized = False
            chassis._sfp_list = []
            chassis.sfp_status_dict = {}
            helper.read_one_line_file.return_value = '0'
            self.assertEqual(chassis.get_num_sfps(), 56)
            for invalid in (-1, 0, 57):
                self.assertIsNone(chassis.get_sfp(invalid))

        expected_names = [f'Ethernet{i}' for i in range(48)]
        expected_names += [f'Ethernet{i}' for i in range(48, 77, 4)]
        for hwsku in ('Questone_2', 'Questone_2A'):
            with self.subTest(hwsku=hwsku):
                sku_ports, _, _ = parse_ports(device_dir / hwsku / 'port_config.ini')
                platform_ports = json.loads((device_dir / hwsku / 'platform.json').read_text())['interfaces']
                self.assertEqual(set(sku_ports), set(expected_names))
                self.assertEqual(set(platform_ports), set(expected_names))

                rows = {}
                db = Mock()
                db.get_table.return_value = rows
                db.mod_entry.side_effect = lambda table, name, fields: rows[name].update(fields)
                migration = types.SimpleNamespace(platform=platform_name, hwsku=hwsku, configDB=db)

                for index, name in enumerate(expected_names, 1):
                    self.assertEqual(int(sku_ports[name]['index']), index)
                    lane_count = len(sku_ports[name]['lanes'].split(','))
                    self.assertEqual(platform_ports[name]['index'].split(','), [str(index)] * lane_count)
                    self.assertEqual(sku_ports[name]['lanes'], platform_ports[name]['lanes'])
                    # Older 2A saves use different names and sometimes have a
                    # trailing comma in the lanes field.
                    saved_name = name if hwsku == 'Questone_2' else f'Ethernet{index}'
                    lanes = sku_ports[name]['lanes'] + (',' if hwsku == 'Questone_2A' and index == 55 else '')
                    rows[saved_name] = {'lanes': lanes, 'index': str(index - 1), 'mtu': '9100'}

                rows['Ethernet100'] = {'lanes': '1000', 'index': '0'}
                migration.platform = 'another_platform'
                migrator(migration)
                db.mod_entry.assert_not_called()
                migration.platform = platform_name
                migrator(migration)
                self.assertEqual(db.mod_entry.call_count, 56)
                self.assertEqual(rows['Ethernet100']['index'], '0')

                for index, name in enumerate(expected_names, 1):
                    saved_name = name if hwsku == 'Questone_2' else f'Ethernet{index}'
                    saved = rows[saved_name]
                    self.assertEqual(saved['index'], str(index))
                    self.assertEqual(saved['mtu'], '9100')
                    sfp = chassis.get_sfp(int(saved['index']))
                    cage = f'SFP{index}' if index <= 48 else f'QSFP{index - 48}'
                    presence = 'sfp_modabs' if index <= 48 else 'qsfp_modprs'
                    bus = index + 1
                    self.assertEqual(sfp.index, index)
                    self.assertEqual(sfp.port_name, cage)
                    self.assertEqual(sfp.get_eeprom_path(), f'/sys/bus/i2c/devices/i2c-{bus}/{bus}-0050/eeprom')
                    self.assertTrue(sfp.get_presence())
                    helper.read_one_line_file.assert_called_with(f'/sys/class/questone2_fpga/{cage}/{presence}')

                db.mod_entry.reset_mock()
                migrator(migration)
                db.mod_entry.assert_not_called()

    def test_breakout_cfg_runs_on_every_migration(self):
        patch_name = '0009-db_migrator-populate-missing-BREAKOUT_CFG-rows.patch'
        self.assertIn(patch_name, self.touched)
        for rel in ('scripts/db_migrator.py', 'tests/db_migrator_test.py',
                    'tests/db_migrator_input/config_db/breakout_cfg_input.json',
                    'tests/db_migrator_input/config_db/breakout_cfg_expected.json',
                    'tests/db_migrator_input/config_db/breakout_cfg_extra_lanes_input.json'):
            self.assertIn(rel, self.touched[patch_name])
        tree = ast.parse(self.patched('scripts/db_migrator.py'))
        common = [n for n in ast.walk(tree)
                  if isinstance(n, ast.FunctionDef) and n.name == 'common_migration_ops']
        self.assertEqual(len(common), 1)
        called = {n.func.attr for n in ast.walk(common[0])
                  if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        self.assertIn('migrate_breakout_cfg', called,
                      'the BREAKOUT_CFG step is not wired into common_migration_ops')
        self.assertIn('class TestBreakoutCfgMigrator', self.patched('tests/db_migrator_test.py'))

    def test_breakout_cfg_populates_missing_rows(self):
        migrate = self.extract_method('scripts/db_migrator.py', 'DBMigrator',
                                      'migrate_breakout_cfg')

        class ConfigDb:
            def __init__(self, ports, breakout=None):
                self.tables = {'PORT': {key: dict(value) for key, value in ports.items()},
                               'BREAKOUT_CFG': {key: dict(value)
                                                for key, value in (breakout or {}).items()}}
                self.writes = []

            def get_table(self, name):
                return {key: dict(value) for key, value in self.tables.get(name, {}).items()}

            def set_entry(self, table, key, entry):
                self.writes.append((table, key, dict(entry)))
                self.tables[table][key] = dict(entry)

        class DeviceInfo:
            def __init__(self, platform_data):
                self.platform_data = platform_data

            def get_platform_json_data(self):
                return self.platform_data

        class Log:
            def __init__(self):
                self.messages = []

            def log_notice(self, message):
                self.messages.append(('notice', message))

            def log_error(self, message):
                self.messages.append(('error', message))

            def log_warning(self, message):
                self.messages.append(('warning', message))

            def warnings(self):
                return [message for level, message in self.messages if level == 'warning']

        class BreakoutCfg:
            """The stub only parses the simple NxSPEED[(lanes)] modes below."""

            def __init__(self, name, mode, properties):
                match = re.match(r'^(\d+)x(\d+)G(?:\[[^\]]*\])?(?:\((\d+)\))?$', mode)
                if not match or mode not in properties['breakout_modes']:
                    raise RuntimeError('unsupported mode {}'.format(mode))
                self.name = name
                self.count = int(match.group(1))
                self.speed = int(match.group(2)) * 1000
                lanes = properties['lanes'].split(',')
                self.assigned = int(match.group(3)) if match.group(3) else len(lanes)
                self.lanes = lanes

            def get_config(self):
                base = int(self.name[len('Ethernet'):])
                per = self.assigned // self.count
                return {'Ethernet{}'.format(base + i * per): {
                    'lanes': ','.join(self.lanes[i * per:(i + 1) * per]),
                    'speed': str(self.speed),
                } for i in range(self.count)}

        def port(lanes, modes):
            lanes = [str(lane) for lane in lanes]
            return {'lanes': ','.join(lanes),
                    'index': ','.join(['0'] * len(lanes)),
                    'breakout_modes': modes}

        qsfp = {
            '1x400G[200G]': ['QSFP'],
            '2x200G': ['QSFP/1', 'QSFP/2'],
            '4x100G': ['QSFP/1', 'QSFP/2', 'QSFP/3', 'QSFP/4'],
            '1x100G[40G](4)': ['QSFP'],
            '4x25G[10G](4)': ['QSFP/1', 'QSFP/2', 'QSFP/3', 'QSFP/4'],
            '4x10G[25G](4)': ['QSFP/1', 'QSFP/2', 'QSFP/3', 'QSFP/4'],
        }
        platform = {'interfaces': {
            'Ethernet0': port(range(217, 225), qsfp),
            'Ethernet16': port(range(201, 209), qsfp),
            'Ethernet40': port(range(33, 41), qsfp),
            'Ethernet160': port(range(25, 33), qsfp),
            'Ethernet248': port(range(41, 49), qsfp),
            'Ethernet264': port([265], {'1x10G': ['SFP3'], '1x10G[1G]': ['SFP3']}),
            'Ethernet280': port(range(281, 289), qsfp),
        }}
        ports = {
            # 1x400G[200G]
            'Ethernet0': {'lanes': ','.join(str(lane) for lane in range(217, 225)),
                          'speed': '400000'},
            # 4x10G[25G](4)
            'Ethernet16': {'lanes': '201', 'speed': '10000'},
            'Ethernet17': {'lanes': '202', 'speed': '10000'},
            'Ethernet18': {'lanes': '203', 'speed': '10000'},
            'Ethernet19': {'lanes': '204', 'speed': '10000'},
            # 1x100G[40G](4): only the first four lanes are in use
            'Ethernet40': {'lanes': '33,34,35,36', 'speed': '100000'},
            # One 10G port on lane 25 only: no platform.json mode matches.
            'Ethernet160': {'lanes': '25', 'speed': '10000'},
            # Existing row, must not be rewritten.
            'Ethernet248': {'lanes': ','.join(str(lane) for lane in range(41, 49)),
                            'speed': '400000'},
            # Two platform modes generate this layout: ambiguous, no row.
            'Ethernet264': {'lanes': '265', 'speed': '10000'},
            # PORT has it but platform.json does not describe it: no row.
            'Ethernet272': {'lanes': '273', 'speed': '10000'},
        }
        existing = {'Ethernet248': {'brkout_mode': '2x200G'}}

        def run(config_db, platform_data=platform):
            log = Log()
            migrate.__globals__.update({
                'log': log,
                'device_info': DeviceInfo(platform_data),
                'BreakoutCfg': BreakoutCfg,
            })
            migrate(types.SimpleNamespace(configDB=config_db))
            return log

        # Exactly one matching mode per parent gets a row; the existing row is
        # kept even though its PORT layout is 1x400G[200G].
        config_db = ConfigDb(ports, existing)
        log = run(config_db)
        self.assertEqual(config_db.writes,
                         [('BREAKOUT_CFG', 'Ethernet0', {'brkout_mode': '1x400G[200G]'}),
                          ('BREAKOUT_CFG', 'Ethernet16', {'brkout_mode': '4x10G[25G](4)'}),
                          ('BREAKOUT_CFG', 'Ethernet40', {'brkout_mode': '1x100G[40G](4)'})])
        self.assertEqual(config_db.tables['BREAKOUT_CFG']['Ethernet248'],
                         {'brkout_mode': '2x200G'})
        self.assertEqual(set(config_db.tables['BREAKOUT_CFG']),
                         {'Ethernet0', 'Ethernet16', 'Ethernet40', 'Ethernet248'})
        self.assertNotIn('Ethernet160', config_db.tables['BREAKOUT_CFG'])
        self.assertNotIn('Ethernet264', config_db.tables['BREAKOUT_CFG'])
        self.assertNotIn('Ethernet272', config_db.tables['BREAKOUT_CFG'])
        self.assertNotIn('Ethernet280', config_db.tables['BREAKOUT_CFG'])

        # No match and several matches warn, naming the port, and add no row.
        warnings = log.warnings()
        self.assertEqual({message.split()[1] for message in warnings},
                         {'Ethernet160', 'Ethernet264'}, warnings)
        self.assertTrue(any('Ethernet160' in message and '0 platform.json mode(s)' in message
                            for message in warnings), warnings)
        self.assertTrue(any('Ethernet264' in message and '2 platform.json mode(s)' in message
                            for message in warnings), warnings)
        self.assertFalse(any('Ethernet272' in message for message in warnings),
                         'a port missing from platform.json was reported')

        # A missing (empty) BREAKOUT_CFG table gets every unique match.
        config_db = ConfigDb(ports)
        run(config_db)
        self.assertEqual({key for _, key, _ in config_db.writes},
                         {'Ethernet0', 'Ethernet16', 'Ethernet40', 'Ethernet248'})

        # The step is idempotent: a second run writes nothing.
        config_db = ConfigDb(ports, existing)
        run(config_db)
        config_db.writes.clear()
        run(config_db)
        self.assertEqual(config_db.writes, [])

        # No platform.json at all: nothing is written.
        config_db = ConfigDb(ports, existing)
        run(config_db, platform_data=None)
        self.assertEqual(config_db.writes, [])
        self.assertEqual(set(config_db.tables['BREAKOUT_CFG']), {'Ethernet248'})

        # A parent whose PORT matches its one-lane-group mode plus an extra
        # port on the remaining parent lanes is not an exact match: no row,
        # warning.
        extra_platform = {'interfaces': dict(platform['interfaces'])}
        extra_platform['interfaces']['Ethernet32'] = port(range(1, 9), qsfp)
        config_db = ConfigDb({'Ethernet32': {'lanes': '1,2,3,4', 'speed': '100000'},
                              'Ethernet36': {'lanes': '5,6,7,8', 'speed': '100000'}})
        log = run(config_db, platform_data=extra_platform)
        self.assertEqual(config_db.writes, [])
        warnings = log.warnings()
        self.assertTrue(any('Ethernet32' in message and '0 platform.json mode(s)' in message
                            for message in warnings), warnings)

    def test_ntp_add_uses_hostname_validation(self):
        main = self.patched('config/main.py')
        start = main.index('def add_ntp_server(')
        body = main[start:main.index('@ntp.command', start)]
        self.assertIn('clicommon.is_hostname(ntp_ip_address)', body)
        self.assertNotIn('association_type != "pool"', body, 'the pool-only hostname check is back')

    def test_is_hostname(self):
        is_hostname = self.extract_function('utilities_common/cli.py', 'is_hostname')
        for value in ['ntp.sonix.network', 'ntp.example.com.', 'ntp-1', 'pool.ntp.org',
                      '_ntp._udp.example.com', 'a' * 63 + '.example.com', '10.10.10.4', '0']:
            self.assertTrue(is_hostname(value), value)
        for value in ['', None, '.', '-ntp.example.com', 'ntp..example.com', 'ntp.example.com/',
                      'ntp example.com', 'ntp,example.com', 'a' * 64 + '.example.com',
                      '.'.join(['a' * 50] * 5), '2001:db8::1', 'ntp.example.com\n']:
            self.assertFalse(is_hostname(value), repr(value))

    def test_warm_reboot_hooks_and_lacp_check(self):
        patch_name = '0007-warm-reboot-add-lifecycle-hooks-and-lacp-fast-rate-check.patch'
        self.assertIn(patch_name, self.touched)
        for rel in ('scripts/fast-reboot', 'scripts/reboot_hooks_helper',
                    'scripts/reboot-hooks.d/10-lacp', 'setup.py', 'tests/reboot_hooks_test.py'):
            self.assertIn(rel, self.touched[patch_name])

        # Verify patched shell scripts have valid bash syntax.
        for rel in ('scripts/fast-reboot', 'scripts/reboot_hooks_helper'):
            run(['bash', '-n', str(self.tmp / rel)], self.tmp)

        # Verify setup.py installs the hook helper and 10-lacp drop-in.
        setup_text = self.patched('setup.py')
        self.assertIn("'scripts/reboot_hooks_helper'", setup_text)
        self.assertIn('"share/sonic/reboot-hooks.d"', setup_text)
        self.assertIn('"scripts/reboot-hooks.d/10-lacp"', setup_text)

        # Ensure patched code carries no fork-specific paths (upstream-ready).
        for rel in ('scripts/fast-reboot', 'scripts/reboot_hooks_helper',
                    'scripts/reboot-hooks.d/10-lacp'):
            self.assertNotIn('kamel', self.patched(rel).lower(), f'fork-specific reference in {rel}')

        # Run the full hook runner + fast-reboot + 10-lacp unit test suite by
        # absolute path in isolated mode (-I) so inherited PYTHONPATH entries
        # (e.g. src/sonic-py-common/tests/__init__.py) cannot shadow self.tmp/tests.
        proc = subprocess.run(
            [sys.executable, '-I', str(self.tmp / 'tests' / 'reboot_hooks_test.py'), '-v'],
            cwd=self.tmp,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_lacp_retry_count_reboot(self):
        proc = subprocess.run(
            [sys.executable, '-m', 'pytest', '--noconftest', '-q', '-p', 'no:cacheprovider',
             str(self.tmp / 'tests' / 'lacp_reboot_backport_test.py')],
            cwd=self.tmp,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_cuj14_show_commands_do_not_traceback(self):
        patches = {
            '0010-show-bmp-tables-handle-missing-bmp-config.patch':
                {'show/main.py', 'tests/show_bmp_test.py'},
            '0011-show-chassis-handle-missing-chassis-app-db.patch':
                {'scripts/voqutil', 'tests/voqutil_no_chassis_db_test.py'},
            '0012-show-muxcable-skip-non-mux-ports.patch':
                {'show/muxcable.py', 'tests/muxcable_test.py'},
        }
        for name, files in patches.items():
            self.assertIn(name, self.touched)
            self.assertTrue(files <= set(self.touched[name]), (name, self.touched[name]))

        main = self.patched('show/main.py')
        self.assertIn("table_config = bmp_keys.get('table', {})", main)
        for table in ('bgp_neighbor_table', 'bgp_rib_in_table', 'bgp_rib_out_table'):
            self.assertIn("table_config.get('{}', 'false')".format(table), main)

        voqutil = self.patched('scripts/voqutil')
        self.assertIn("CHASSIS_APP_DB = 'CHASSIS_APP_DB'", voqutil)
        self.assertNotIn('self.db.CHASSIS_APP_DB', voqutil)
        self.assertIn('def chassis_app_db_available(', voqutil)
        self.assertIn('System neighbors are not supported on this platform', voqutil)
        self.assertIn('System LAGs are not supported on this platform', voqutil)

        muxcable = self.patched('show/muxcable.py')
        self.assertIn('def is_port_in_mux_cable_config(port):', muxcable)
        for function in ('debugdumpregisters', 'queueinfo'):
            start = muxcable.index('def {}(db, port'.format(function))
            body = muxcable[start:muxcable.index('\n@muxcable.command', start)]
            check = body.index('is_port_in_mux_cable_config(port)')
            self.assertLess(check, body.index('update_and_get_response_for_xcvr_cmd('),
                            '{} waits for xcvrd before checking the mux table'.format(function))
            self.assertIn('Not Y-cable port', body)

    def test_cuj14_usercache_and_system_health(self):
        for name, files in {
            '0013-cli-usercache-shared-cache-permissions.patch':
                {'utilities_common/cli.py', 'tests/usercache_test.py',
                 'tests/icmp_test.py'},
            '0014-show-system-health-read-healthd-snapshot.patch':
                {'show/system_health.py', 'tests/system_health_test.py'},
        }.items():
            self.assertIn(name, self.touched)
            self.assertTrue(files <= set(self.touched[name]), (name, self.touched[name]))

        cli = self.patched('utilities_common/cli.py')
        self.assertIn('def _prepare_cache_root(self, cache_dir):', cli)
        self.assertIn('self.owner_uid = os.geteuid()', cli)
        self.assertIn('user_directory = os.path.join(self.cache_dir, self.cache_directory_suffix)', cli)
        self.assertIn('app_directory = os.path.join(user_directory, self.app_name)', cli)
        self.assertIn('os.mkdir(path, 0o700)', cli)
        self.assertIn('self._check_directory(path, self.owner_uid)', cli)
        self.assertNotIn('0o777', cli)

        system_health = self.patched('show/system_health.py')
        self.assertIn('def get_system_health_status_from_state_db():', system_health)
        self.assertIn("SYSTEM_HEALTH_SNAPSHOT_FIELD = 'stats_json'", system_health)
        self.assertIn('System health data is not available yet', system_health)
        self.assertIn('Permission denied reading system health data from STATE_DB', system_health)
        self.assertNotIn('Root privileges are required', system_health)

        healthd = (ROOT / 'src/system-health/scripts/healthd').read_text()
        self.assertIn("'stats_json', json.dumps(snapshot", healthd)
        self.assertIn("'ignore':", healthd)

        boot = (ROOT / 'files/build_templates/sonic_debian_extension.j2').read_text()
        self.assertIn(r"printf 'd\t/tmp/cache 1777 root root -\n'", boot)
        swss = (ROOT / 'files/scripts/swss.sh').read_text()
        self.assertIn('install -d -m 1777 /tmp/cache', swss)
        finalizer = (ROOT / 'files/image_config/warmboot-finalizer/finalize-warmboot.sh').read_text()
        self.assertIn('function restore_counters_permissions()', finalizer)
        self.assertIn('chown root:root "$cache_root"', finalizer)
        self.assertIn('chmod 1777 "$cache_root"', finalizer)
        self.assertIn('chown -R "$cache_uid" "$cache_entry"', finalizer)
        self.assertIn('find "$cache_entry" -type d -exec chmod 0700 {} +', finalizer)
        self.assertNotIn('chown -R admin:admin /tmp/cache', finalizer)
        self.assertIn('restore_counters_permissions /tmp/cache', finalizer)

    def test_watermark_and_pg_drop_skip_stale_oids(self):
        patch_name = '0016-watermark-pg-drop-skip-stale-oids.patch'
        self.assertIn(patch_name, self.touched)
        for rel in ('scripts/watermarkstat', 'scripts/pg-drop',
                    'tests/watermarkstat_test.py', 'tests/pgdropstat_test.py'):
            self.assertIn(rel, self.touched[patch_name])

        watermark = self.patched('scripts/watermarkstat')
        self.assertIn('if port_oid not in self.port_name_map:', watermark)
        self.assertIn('Warning: skipped {} counter map entries for removed port OIDs', watermark)
        self.assertIn("Queue Type is not available in table", watermark)
        self.assertIn("Queue index is not available in table", watermark)
        self.assertIn("Priority group index is not available in table", watermark)
        self.assertIn("print(\"Port is not available in table", watermark)

        pgdrop = self.patched('scripts/pg-drop')
        self.assertIn('if port_oid not in self.port_name_map[ns]:', pgdrop)
        self.assertIn('Warning: skipped {} counter map entries for removed port OIDs', pgdrop)
        self.assertIn("Port is not available for oid", pgdrop)
        self.assertIn("Priority group index is not available for oid", pgdrop)

        self.assertIn('stale_counter_oids', self.patched('tests/watermarkstat_test.py'))
        self.assertIn('replace_counter_db_stale_file', self.patched('tests/pgdropstat_test.py'))


if __name__ == '__main__':
    unittest.main()
