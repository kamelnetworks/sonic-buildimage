"""Check the carried sonic-platform-daemons quilt series against the pin (#237).

slave.mk applies src/sonic-platform-daemons.patch/series with quilt (via
$(SONIC_XCVRD_PY*)_PATCH_ROOT) before building the sonic_xcvrd wheel. This test
verifies:
  - the series file matches *.patch in src/sonic-platform-daemons.patch;
  - rules/sonic-xcvrd.mk, rules/sonic-xcvrd.dep, slave.mk, and Makefile.cache
    wire patch application and build-cache invalidation for the series;
  - every patch applies cleanly in order with patch(1) --fuzz=0 to the pinned
    src/sonic-platform-daemons submodule checkout;
  - the patched sonic-xcvrd SFF TX-disable read-back/retry, per-port lock
    serialization, and existing SffManagerTask tests pass.

Run with: python3 -m pytest tests/test_sonic_platform_daemons_patch.py
"""

import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]
PATCH_DIR = ROOT / 'src/sonic-platform-daemons.patch'
SUBMODULE = ROOT / 'src/sonic-platform-daemons'
PLATFORM_COMMON = ROOT / 'src/sonic-platform-common'
PY_COMMON = ROOT / 'src/sonic-py-common'
TX_DISABLE_PATCH = '0001-xcvrd-verify-and-retry-sff-tx-disable-writes.patch'


def run(cmd, cwd, **kwargs):
    return subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, check=True, **kwargs)


class SonicPlatformDaemonsPatchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which('git'):
            raise unittest.SkipTest('git not found')
        if not shutil.which('patch'):
            raise unittest.SkipTest('patch not found')
        if not (SUBMODULE / 'sonic-xcvrd/setup.py').is_file():
            raise unittest.SkipTest(
                f'{SUBMODULE.relative_to(ROOT)} is not checked out '
                '(scripts/run-fork-unit-tests.sh initialises it)'
            )
        if not (PLATFORM_COMMON / 'setup.py').is_file():
            raise unittest.SkipTest(
                f'{PLATFORM_COMMON.relative_to(ROOT)} is not checked out '
                '(scripts/run-fork-unit-tests.sh initialises it)'
            )

        cls.series = [
            line.split('#', 1)[0].strip()
            for line in (PATCH_DIR / 'series').read_text().splitlines()
            if line.split('#', 1)[0].strip()
        ]
        cls.tree = Path(tempfile.mkdtemp(prefix='sonic-platform-daemons-patch-'))
        archive = subprocess.run(
            ['git', 'archive', '--format=tar', 'HEAD'],
            cwd=SUBMODULE,
            capture_output=True,
            check=True,
        ).stdout
        with tarfile.open(fileobj=io.BytesIO(archive)) as source:
            source.extractall(cls.tree, filter='data')
        for name in cls.series:
            run(
                [
                    'patch', '-p1', '--fuzz=0', '--forward', '--batch', '--silent',
                    '--no-backup-if-mismatch', '-i', str(PATCH_DIR / name),
                ],
                cls.tree,
            )

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tree, ignore_errors=True)

    def test_series_matches_directory(self):
        self.assertTrue(self.series, 'series is empty')
        self.assertIn(TX_DISABLE_PATCH, self.series)
        self.assertEqual(len(self.series), len(set(self.series)), 'duplicate patch in series')
        patches = sorted(p.name for p in PATCH_DIR.glob('*.patch'))
        self.assertEqual(sorted(self.series), patches, 'series and *.patch files differ')
        for name in self.series:
            headers = re.findall(
                r'^diff --git a/(\S+) b/\1$',
                (PATCH_DIR / name).read_text(),
                re.MULTILINE,
            )
            self.assertTrue(headers, f'{name} has no diff headers')

    def test_submodule_matches_pin(self):
        pin = run(['git', 'rev-parse', 'HEAD:src/sonic-platform-daemons'], ROOT).stdout.strip()
        actual = run(['git', 'rev-parse', 'HEAD'], SUBMODULE).stdout.strip()
        self.assertEqual(actual, pin, 'sonic-platform-daemons checkout differs from the pin')

    def test_build_and_cache_wiring(self):
        mk = (ROOT / 'rules/sonic-xcvrd.mk').read_text()
        self.assertIn('$(SONIC_XCVRD_PY3)_PATCH_ROOT = $(SRC_PATH)/sonic-platform-daemons', mk)
        self.assertIn('$(SONIC_XCVRD_PY2)_PATCH_ROOT = $(SRC_PATH)/sonic-platform-daemons', mk)

        dep = (ROOT / 'rules/sonic-xcvrd.dep').read_text()
        self.assertIn('$(SONIC_XCVRD_PY2)_PATCH_ROOT).patch/', dep)

        slave = (ROOT / 'slave.mk').read_text()
        self.assertIn('$($*_PATCH_ROOT)', slave)

        cache = (ROOT / 'Makefile.cache').read_text()
        self.assertIn('$($(pkg)_PATCH_ROOT)', cache)

    def _patched_env(self):
        patched_xcvrd = self.tree / 'sonic-xcvrd'
        env = dict(os.environ)
        env['PYTHONPATH'] = f'{patched_xcvrd}:{PLATFORM_COMMON}:{PY_COMMON}'
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        return env

    def test_sff_mgr_tx_disable_and_lock_unit_tests(self):
        patched_xcvrd = self.tree / 'sonic-xcvrd'
        test_file = patched_xcvrd / 'tests' / 'test_sff_mgr_tx_disable.py'
        self.assertTrue(test_file.is_file(), f'missing {test_file}')

        # First confirm imports resolve to the patched tree, not the pinned submodule.
        probe = subprocess.run(
            [
                sys.executable, '-c',
                'import tests.test_sff_mgr_tx_disable, xcvrd.sff_mgr as s; print(s.__file__)',
            ],
            cwd=patched_xcvrd,
            env=self._patched_env(),
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(probe.returncode, 0, probe.stdout + probe.stderr)
        self.assertTrue(
            Path(probe.stdout.strip()).resolve().is_relative_to(patched_xcvrd.resolve()),
            f'xcvrd.sff_mgr resolved outside patched tree: {probe.stdout.strip()}',
        )

        proc = subprocess.run(
            [sys.executable, str(test_file), '-v'],
            cwd=patched_xcvrd,
            env=self._patched_env(),
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_existing_upstream_sff_mgr_tests_still_pass(self):
        patched_xcvrd = self.tree / 'sonic-xcvrd'
        script = textwrap.dedent('''
            import sys, types
            from unittest.mock import MagicMock

            try:
                import swsscommon  # noqa: F401
            except ImportError:
                p = types.ModuleType('swsscommon')
                m = types.ModuleType('swsscommon.swsscommon')
                m.CFG_PORT_TABLE_NAME = 'PORT'
                m.APP_PORT_TABLE_NAME = 'PORT_TABLE'
                m.STATE_PORT_TABLE_NAME = 'PORT_TABLE'
                m.STATE_TRANSCEIVER_INFO_TABLE_NAME = 'TRANSCEIVER_INFO'
                m.FieldValuePairs = lambda pairs: list(pairs)
                m.Table = MagicMock()
                m.ProducerStateTable = MagicMock()
                m.SubscriberStateTable = MagicMock()
                m.Select = MagicMock()
                m.SonicDBConfig = MagicMock()
                m.SonicV2Connector = MagicMock()
                m.DBConnector = MagicMock()
                m.ConfigDBConnector = MagicMock()
                p.swsscommon = m
                sys.modules['swsscommon'] = p
                sys.modules['swsscommon.swsscommon'] = m

            try:
                import natsort  # noqa: F401
            except ImportError:
                n = types.ModuleType('natsort')
                n.natsorted = sorted
                sys.modules['natsort'] = n

            try:
                import pytest  # noqa: F401
            except ImportError:
                pt = types.ModuleType('pytest')
                pt.mark = MagicMock()
                pt.mark.parametrize = lambda *a, **k: (lambda fn: fn)
                sys.modules['pytest'] = pt

            import tests.test_xcvrd as tx
            cls = [v for v in vars(tx).values()
                   if isinstance(v, type) and hasattr(v, 'test_SffManagerTask_task_worker')][0]
            inst = cls()
            for name in (
                'test_SffManagerTask_task_worker',
                'test_SffManagerTask_enable_high_power_class',
                'test_SffManagerTask_xcvr_api_none_in_task_worker',
                'test_SffManagerTask_handle_port_change_event',
                'test_SffManagerTask_get_active_lanes_for_lport',
                'test_SffManagerTask_get_active_lanes_for_lport_with_invalid_input',
            ):
                getattr(inst, name)()
        ''')
        proc = subprocess.run(
            [sys.executable, '-c', script],
            cwd=patched_xcvrd,
            env=self._patched_env(),
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == '__main__':
    unittest.main()
