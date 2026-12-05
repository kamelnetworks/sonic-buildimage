"""Check the sonic-utilities quilt series (src/sonic-utilities.patch).

slave.mk applies src/<module>.patch/series with quilt before building the
module's wheel, so a stale series breaks the image build hours in. This test
applies the series to the pinned src/sonic-utilities checkout (no build) and
checks the behaviour the patches add:

  - 0001: 'config ntp add' accepts a hostname for a server association, as
    sonic-ntp.yang (NTP_SERVER keyed on inet:host) allows (#129). The
    validator, utilities_common.cli.is_hostname(), is exercised here without
    importing sonic-utilities (that needs swsscommon).
  - 0005: 'config interface breakout' gives the new ports the mtu and fec of
    the ports they replace (#197, #225), except that a target mode generating
    rs (PAM4) keeps rs, 10G children never inherit rs, and 1G children never
    inherit an active fec. ConfigMgmtDPB._inheritPortAttrs() is run here
    against a stub data tree.
  - 0007: warm/fast/express reboot lifecycle hooks (object / prepare / undo),
    --force, and the 10-lacp partner fast-rate check (#229). The patched hook
    runner, fast-reboot option parser/wiring, and 10-lacp hook are exercised
    via the patch's tests/reboot_hooks_test.py suite.
  - 0008: warm-reboot stops the database and other non-LACP services before
    teamd, runs the old post-loop tail before the teamd stop, and caches
    teamd's warm flag for scripts/teamd.sh stop() (#246). The in-tree
    files/scripts/teamd.sh start/stop flag handling is tested here too.

Needs git. Run with: python3 -m pytest tests/test_sonic_utilities_patch.py
"""
import ast
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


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

    def extract_function(self, path, name):
        """Compile one top-level function of a patched file, without importing it."""
        module = ast.parse(self.patched(path))
        nodes = [n for n in module.body if isinstance(n, ast.FunctionDef) and n.name == name]
        self.assertEqual(len(nodes), 1, f'{name} not found once in {path}')
        namespace = {}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), path, 'exec'), namespace)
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

    def extract_shell_function(self, text, name):
        """Return one top-level bash function, including its body."""
        match = re.search(rf'(?m)^(?:function )?{re.escape(name)}\(\)', text)
        self.assertIsNotNone(match, f'{name} not found in shell script')
        start = match.start()
        opening = text.index('{', match.end())
        depth = 0
        for pos in range(opening, len(text)):
            if text[pos] == '{':
                depth += 1
            elif text[pos] == '}':
                depth -= 1
                if depth == 0:
                    return text[start:pos + 1]
        self.fail(f'unterminated bash function {name}')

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

        # 1x100G -> 4x25G: the children get the parent's mtu and fec
        children = {f'Ethernet{i}': {'lanes': str(65 + i), 'speed': '25000'} for i in range(4)}
        out = run({'Ethernet0': {'lanes': '65,66,67,68', 'mtu': '9216', 'fec': 'rs'}}, children)
        self.assertEqual({(e['mtu'], e['fec']) for e in out.values()}, {('9216', 'rs')})
        self.assertEqual(sorted(out), sorted(children))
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

    def test_warm_reboot_stops_database_and_tail_before_teamd(self):
        patch_name = '0008-warm-reboot-minimize-teamd-down-gap.patch'
        self.assertIn(patch_name, self.touched)
        self.assertEqual(self.touched[patch_name], ['scripts/fast-reboot'])

        fast = self.patched('scripts/fast-reboot')
        run(['bash', '-n', str(self.tmp / 'scripts/fast-reboot')], self.tmp)

        pre_line = next(line for line in fast.splitlines()
                        if line.startswith('PRE_TEAMD_SERVICES='))
        pre_services = shlex.split(pre_line.split('=', 1)[1].strip('"'))
        for service in ('gnmi', 'mgmt-framework', 'telemetry', 'restapi', 'snmp',
                        'eventd', 'sysmgr', 'bmp', 'otel', 'macsec', 'dhcp_relay',
                        'dhcp_server', 'iccpd', 'redfish', 'bgp'):
            self.assertIn(service, pre_services)

        stop_pre = self.extract_shell_function(fast, 'stop_services_before_teamd')
        self.assertLess(stop_pre.index('for service in ${PRE_TEAMD_SERVICES}'),
                        stop_pre.index('stop_service database'))
        for forbidden in ('stop_service teamd', 'stop_service syncd', 'stop_service swss'):
            self.assertNotIn(forbidden, stop_pre)

        loop_start = fast.index('for service in ${SERVICES_TO_STOP}; do')
        loop_end = fast.index('\ndone\n\n# Stop the docker container engine', loop_start)
        loop = fast[loop_start:loop_end]
        positions = [
            loop.index('execute_in_namespaces all backup_database'),
            loop.index('stop_services_before_teamd'),
            loop.index('run_pre_teamd_shutdown_tail'),
            loop.index('stop_service $service'),
        ]
        self.assertEqual(positions, sorted(positions),
                         'backup/non-LACP/tail must run before the teamd stop')
        self.assertLess(fast.index('stop_service $service'),
                        fast.index('systemctl stop docker.service'))

        tail = self.extract_shell_function(fast, 'run_pre_teamd_shutdown_tail')
        tail_markers = [
            'echo "User issued',
            'record_reboot_marker',
            '\n    sync\n',
            'PLATFORM_FWUTIL_AU_REBOOT_HANDLE',
            '${WATCHDOG_UTIL} arm',
            '${DEVPATH}/${PLATFORM}/${PLATFORM_PLUGIN}',
            'logs_before_reboot',
        ]
        tail_positions = [tail.index(marker) for marker in tail_markers]
        self.assertEqual(tail_positions, sorted(tail_positions))
        self.assertNotIn('sleep 1', tail)
        self.assertLess(fast.index('run_pre_teamd_shutdown_tail'),
                        fast.index('exec ${REBOOT_METHOD}'))
        self.assertLess(fast.index('${WATCHDOG_UTIL} arm'),
                        fast.index('exec ${REBOOT_METHOD}'))

        cache_fn = self.extract_shell_function(fast, 'cache_service_warm_boot')
        self.assertIn('WARM_RESTART_ENABLE_TABLE|system', cache_fn)
        self.assertIn('WARM_RESTART_ENABLE_TABLE|${service}', cache_fn)
        self.assertIn('${WARM_BOOT_CACHE_DIR}/${service}-warm-boot${DEV}', cache_fn)
        for service in ('teamd', 'syncd'):
            self.assertLess(fast.index(f'execute_in_namespaces all cache_service_warm_boot {service}'),
                            fast.index('for service in ${SERVICES_TO_STOP}; do'))
        self.assertIn('rm -f "${WARM_BOOT_CACHE_DIR}"/*-warm-boot*',
                      self.extract_shell_function(fast, 'clear_boot'))
        self.assertIn('CACHED_IS_ASIC[$service]',
                      self.extract_shell_function(fast, 'stop_service'))

    def test_teamd_warm_flag_is_true_and_cached_for_stop(self):
        teamd_path = ROOT / 'files/scripts/teamd.sh'
        teamd = teamd_path.read_text()
        run(['bash', '-n', str(teamd_path)], ROOT)

        check = self.extract_shell_function(teamd, 'check_warm_boot')
        self.assertLess(check.index('${TEAMD_WARM_BOOT_CACHE}${DEV}'),
                        check.index('WARM_RESTART_ENABLE_TABLE|system'))
        self.assertIn('validate_restore_count teammgrd',
                      self.extract_shell_function(teamd, 'start'))
        stop = self.extract_shell_function(teamd, 'stop')
        self.assertIn('check_warm_boot', stop)
        self.assertIn('FAST_BOOT="false"', stop)
        self.assertLess(stop.index('if [[ x"$WARM_BOOT" == x"true" ]]'),
                        stop.index('check_fast_boot'),
                        'stop() must not query FAST_RESTART after the database went away')

        syncd_path = ROOT / 'files/scripts/syncd_common.sh'
        syncd = syncd_path.read_text()
        run(['bash', '-n', str(syncd_path)], ROOT)
        syncd_check = self.extract_shell_function(syncd, 'check_warm_boot')
        self.assertLess(syncd_check.index('${SERVICE}-warm-boot${DEV}'),
                        syncd_check.index('WARM_RESTART_ENABLE_TABLE|system'))
        syncd_stop = self.extract_shell_function(syncd, 'stop')
        self.assertIn('FAST_BOOT="false"', syncd_stop)
        self.assertLess(syncd_stop.index('if [[ x"$WARM_BOOT" == x"true" ]]'),
                        syncd_stop.index('check_fast_boot'),
                        'syncd stop() must not query FAST_RESTART after the database went away')

        validate = self.extract_shell_function(teamd, 'validate_restore_count')
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            cache = td / 'teamd-warm-boot'
            cache.write_text('true\n')
            db = td / 'db'
            db.write_text('#!/bin/bash\n'
                          'if [[ "$*" == *"WARM_RESTART_TABLE|teammgrd"* ]]; then echo 1; fi\n')
            db.chmod(0o755)
            script = ('set -u\n'
                      f'TEAMD_WARM_BOOT_CACHE={shlex.quote(str(td / "teamd-warm-boot"))}\n'
                      'DEV=; SERVICE=teamd; SONIC_DB_CLI=/bin/false\n'
                      f'{check}\n'
                      'check_warm_boot\n'
                      'printf "%s\\n" "$WARM_BOOT"\n')
            proc = run(['bash', '-c', script], td)
            self.assertEqual(proc.stdout.strip(), 'true',
                             'cached true flag must survive a stopped STATE_DB')

            cache.unlink()
            script = ('set -u\n'
                      f'TEAMD_WARM_BOOT_CACHE={shlex.quote(str(td / "teamd-warm-boot"))}\n'
                      'DEV=; SERVICE=teamd; SONIC_DB_CLI=/bin/false\n'
                      f'{check}\n'
                      'check_warm_boot\n'
                      'printf "%s\\n" "$WARM_BOOT"\n')
            proc = run(['bash', '-c', script], td)
            self.assertEqual(proc.stdout.strip(), 'false',
                             'without a cache the live database decides the flag')

            syncd_cache = td / 'syncd-warm-boot'
            syncd_cache.write_text('true\n')
            script = ('set -u\n'
                      f'WARM_BOOT_CACHE_DIR={shlex.quote(str(td))}\n'
                      'DEV=; SERVICE=syncd; SONIC_DB_CLI=/bin/false\n'
                      f'{syncd_check}\n'
                      'check_warm_boot\n'
                      'printf "%s\\n" "$WARM_BOOT"\n')
            proc = run(['bash', '-c', script], td)
            self.assertEqual(proc.stdout.strip(), 'true',
                             'cached syncd flag must survive a stopped STATE_DB')

            script = ('set -u\n'
                      'WARM_BOOT=true; SERVICE=teamd\n'
                      f'SONIC_DB_CLI={shlex.quote(str(db))}\n'
                      f'{validate}\n'
                      'validate_restore_count teammgrd\n'
                      'printf "%s\\n" "$WARM_BOOT"\n')
            proc = run(['bash', '-c', script], td)
            self.assertEqual(proc.stdout.strip(), 'true',
                             'start() must validate the restore count written by teammgrd')


if __name__ == '__main__':
    unittest.main()
