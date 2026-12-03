"""Regression checks for the carried libnl3 patch series.

#43 removed the native-build systempaths=unconfined relaxation and replaced it
with a libnl3 test-only skip. Keep both halves together: reintroducing the
global unmask, removing the series entry, or dropping the skip patch would
otherwise only show up in a full package build.
"""
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MAKEFILE = ROOT / 'Makefile.work'
PATCH_DIR = ROOT / 'src/libnl3/patch'
NETNS_SKIP = 'skip-tests-when-having-no-private-netns.patch'
MOUNT_SKIP = 'skip-netns-tests-when-systempaths-are-masked.patch'


class Libnl3PatchSeriesTest(unittest.TestCase):
    def series(self):
        return [line.strip() for line in (PATCH_DIR / 'series').read_text().splitlines()
                if line.strip() and not line.startswith('#')]

    def test_native_build_does_not_unmask_system_paths(self):
        makefile = MAKEFILE.read_text()
        start = makefile.index('ifeq ($(strip $(SONIC_CONFIG_USE_NATIVE_DOCKERD_FOR_BUILD)),y)')
        native = makefile[start:makefile.index('else', start)]
        self.assertNotIn('systempaths=unconfined', native)

    def test_series_matches_patch_directory_and_order(self):
        series = self.series()
        self.assertEqual(len(series), len(set(series)), 'duplicate patch in series')
        self.assertEqual(sorted(series), sorted(p.name for p in PATCH_DIR.glob('*.patch')),
                         'series must include every carried libnl3 patch exactly once')
        self.assertIn(MOUNT_SKIP, series)
        self.assertEqual(series.index(MOUNT_SKIP), series.index(NETNS_SKIP) + 1,
                         'the mount-failure skip must follow the upstream netns skip')

    def test_mount_failure_skips_only_the_netns_suite(self):
        patch = (PATCH_DIR / MOUNT_SKIP).read_text()
        self.assertIn('tests/nl-test-util.c', patch)
        self.assertIn('if (r != 0 && errno == EPERM)', patch)
        self.assertIn('return nsdata;', patch)
        self.assertNotIn('cksuite-all-netns.c', patch)


if __name__ == '__main__':
    unittest.main()
