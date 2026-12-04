"""Check the #228 patches against the pinned transceiver submodules.

slave.mk applies src/<submodule>.patch/series when it builds the platform-common
and sonic-xcvrd wheels.  This test applies the series to temporary copies of the
pinned trees, without a build, and runs the #228 identifier/cache and xcvrd
retry regression tests.  The xcvrd patch is also checked on its own, without any
preceding patches (notably #241's SFF TX-disable series).
"""

import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
COMMON = ROOT / 'src/sonic-platform-common'
DAEMONS = ROOT / 'src/sonic-platform-daemons'
PY_COMMON = ROOT / 'src/sonic-py-common'
COMMON_PATCH_DIR = ROOT / 'src/sonic-platform-common.patch'
DAEMONS_PATCH_DIR = ROOT / 'src/sonic-platform-daemons.patch'
COMMON_PATCH = '0002-sonic_xcvr-reject-unstable-identifiers-and-refresh-cached-APIs.patch'
DAEMONS_PATCH = '0002-xcvrd-reject-incomplete-transceiver-info-and-retry.patch'
COMMON_TEST = Path('tests/sonic_xcvr/test_issue228_identifier_stability.py')
DAEMONS_TEST = Path('tests/test_xcvrd_issue228.py')


def run(cmd, cwd, env=None):
    return subprocess.run(cmd, cwd=cwd, env=env, text=True,
                          capture_output=True, check=True)


def series(patch_dir):
    return [line.split('#', 1)[0].strip()
            for line in (patch_dir / 'series').read_text().splitlines()
            if line.split('#', 1)[0].strip()]


def extract(submodule, destination):
    archive = subprocess.run(
        ['git', 'archive', '--format=tar', 'HEAD'],
        cwd=submodule, capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as source:
        source.extractall(destination, filter='data')


def apply_patches(tree, patch_dir, patches):
    for name in patches:
        result = subprocess.run(
            ['patch', '-p1', '--fuzz=0', '--forward', '--batch', '--silent',
             '--no-backup-if-mismatch', '-i', str(patch_dir / name)],
            cwd=tree, capture_output=True, text=True)
        if result.returncode != 0:
            raise AssertionError(f'{name}: {result.stdout}{result.stderr}')


class SonicPlatformIssue228PatchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for tool in ('git', 'patch'):
            if not shutil.which(tool):
                raise unittest.SkipTest(f'{tool} not found')
        for submodule in (COMMON, DAEMONS):
            if not (submodule / '.git').exists():
                raise unittest.SkipTest(
                    f'{submodule.relative_to(ROOT)} is not checked out')
            pin = run(['git', 'rev-parse', f'HEAD:{submodule.relative_to(ROOT)}'],
                      ROOT).stdout.strip()
            actual = run(['git', 'rev-parse', 'HEAD'], submodule).stdout.strip()
            if actual != pin:
                raise unittest.SkipTest(
                    f'{submodule.relative_to(ROOT)} checkout differs from the pin')

    def test_patch_series_are_complete(self):
        common = series(COMMON_PATCH_DIR)
        daemons = series(DAEMONS_PATCH_DIR)
        self.assertIn(COMMON_PATCH, common)
        self.assertIn(DAEMONS_PATCH, daemons)
        for patch_dir, entries in ((COMMON_PATCH_DIR, common),
                                   (DAEMONS_PATCH_DIR, daemons)):
            self.assertEqual(len(entries), len(set(entries)),
                             f'duplicate patch in {patch_dir.name}/series')
            self.assertEqual(sorted(entries),
                             sorted(p.name for p in patch_dir.glob('*.patch')),
                             f'{patch_dir.name}/series and *.patch differ')

    def test_common_patch_and_identifier_tests(self):
        with tempfile.TemporaryDirectory(prefix='platform-common-issue228-') as tmp:
            tree = Path(tmp)
            extract(COMMON, tree)
            apply_patches(tree, COMMON_PATCH_DIR, series(COMMON_PATCH_DIR))
            env = dict(os.environ,
                       PYTHONPATH=f'{tree}:{PY_COMMON}',
                       PYTHONDONTWRITEBYTECODE='1')
            proc = subprocess.run(
                [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
                 '-o', 'addopts=', str(COMMON_TEST),
                 'tests/sonic_xcvr/test_sfp_base.py',
                 'tests/sonic_xcvr/test_xcvr_api_factory.py'],
                cwd=tree, env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def _run_daemons_tests(self, tree, common_tree):
        xcvrd = tree / 'sonic-xcvrd'
        test_file = xcvrd / DAEMONS_TEST
        self.assertTrue(test_file.is_file(), f'missing {test_file}')
        env = dict(os.environ,
                   PYTHONPATH=f'{xcvrd}:{common_tree}:{PY_COMMON}',
                   PYTHONDONTWRITEBYTECODE='1')
        proc = subprocess.run(
            [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
             '-o', 'addopts=', str(test_file), 'tests/test_xcvrd.py',
             '-k', 'wrapper_get_transceiver_info or blank_vendor or is_valid_xcvr'],
            cwd=xcvrd, env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_daemons_patch_alone_and_with_preceding_patches(self):
        entries = series(DAEMONS_PATCH_DIR)
        index = entries.index(DAEMONS_PATCH)
        with tempfile.TemporaryDirectory(prefix='platform-common-issue228-') as common_tmp, \
                tempfile.TemporaryDirectory(prefix='platform-daemons-issue228-alone-') as alone_tmp, \
                tempfile.TemporaryDirectory(prefix='platform-daemons-issue228-with-') as with_tmp:
            common_tree = Path(common_tmp)
            extract(COMMON, common_tree)
            apply_patches(common_tree, COMMON_PATCH_DIR, series(COMMON_PATCH_DIR))

            # Without any preceding series (in particular, without #241).
            alone = Path(alone_tmp)
            extract(DAEMONS, alone)
            apply_patches(alone, DAEMONS_PATCH_DIR, [DAEMONS_PATCH])
            self._run_daemons_tests(alone, common_tree)

            # After every patch that precedes ours in the series.
            with_preceding = Path(with_tmp)
            extract(DAEMONS, with_preceding)
            apply_patches(with_preceding, DAEMONS_PATCH_DIR, entries[:index + 1])
            self._run_daemons_tests(with_preceding, common_tree)


if __name__ == '__main__':
    unittest.main()
