"""Bound and atomically write the persistent rwcache artifact cache.

Two things are exercised here, without a build:

  * scripts/prune-dpkg-cache.sh removes entries older than 14 days and, when
    the cache filesystem is above 75% full, the least-recently-modified
    entries until it is below 60%. Concurrent prunes are serialized with
    flock, and the script never fails the job.
  * Makefile.cache writes each .tgz under a temporary name and renames it into
    place, removes the temporary file if writing fails, and treats a corrupt
    entry on load as a miss (delete and rebuild).

The cache test drives the real slave.mk/Makefile.cache rules in a scratch
worktree of this checkout (plus its uncommitted changes), using a synthetic
SONIC_COPY_DEBS target so no package or image is built.

Run with: python3 -m pytest tests/test_dpkg_cache_io.py
"""
import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
PRUNE = ROOT / 'scripts/prune-dpkg-cache.sh'
GIT_ENV = dict(os.environ,
               GIT_AUTHOR_NAME='test', GIT_AUTHOR_EMAIL='test@example.invalid',
               GIT_COMMITTER_NAME='test', GIT_COMMITTER_EMAIL='test@example.invalid')
TARGET = 'target/debs/trixie/rwcache-test.deb'


def run(cmd, cwd, **kw):
    return subprocess.run(cmd, cwd=cwd, check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=GIT_ENV, **kw)


class PruneCacheTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='dpkg-cache-prune-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        # df sees only the artifact tree plus a fixed "other data" baseline, so
        # deleting entries visibly lowers the usage percentage.
        (self.bin / 'df').write_text('''#!/bin/bash
dir="${!#}"
total=${DF_TOTAL_KB:-1000000}
base=${DF_BASE_KB:-0}
used=$(find "$dir" -type f -printf '%s\\n' 2>/dev/null | awk '{s += $1} END {printf "%d", (s + 1023) / 1024}')
used=$((base + used))
avail=$((total - used))
[[ $total -gt 0 ]] || total=1
echo "Filesystem 1K-blocks Used Available Use% Mounted on"
echo "fakefs $total $used $avail $((used * 100 / total))% $dir"
''')
        (self.bin / 'df').chmod(0o755)
        self.cache = self.root / 'cache'
        self.cache.mkdir()

    def prune(self, **env_extra):
        env = dict(os.environ, PATH=f'{self.bin}:{os.environ["PATH"]}')
        env.update(env_extra)
        return subprocess.run(['bash', str(PRUNE), str(self.cache)], text=True,
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def entry(self, name, age_seconds=0, size=0):
        path = self.cache / name
        path.write_bytes(b'x' * size)
        stamp = time.time() - age_seconds
        os.utime(path, (stamp, stamp))
        return path

    def test_removes_old_entries_and_keeps_fresh_ones(self):
        old = self.entry('old.tgz', age_seconds=15 * 86400)
        fresh = self.entry('fresh.tgz', age_seconds=60)
        not_an_entry = self.entry('old.txt', age_seconds=15 * 86400)
        result = self.prune(DF_TOTAL_KB='1000000')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(not_an_entry.exists())
        self.assertIn('before:', result.stdout)
        self.assertIn('after:', result.stdout)
        self.assertIn('removed 1 entries older than 14 days', result.stdout)

    def test_high_watermark_trims_lru_until_below_low_watermark(self):
        entries = [self.entry(f'entry-{i:02d}.tgz', age_seconds=(10 - i) * 60,
                              size=4096) for i in range(10)]
        # 10 entries x 4 KiB + 50 KiB baseline = 90% of the fake 100 KiB fs.
        result = self.prune(DF_TOTAL_KB='100', DF_BASE_KB='50')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('before: 90.0% used', result.stdout)
        self.assertTrue(entries[8].exists(), 'the two newest entries must stay')
        self.assertTrue(entries[9].exists(), 'the two newest entries must stay')
        for entry in entries[:8]:
            self.assertFalse(entry.exists(), f'{entry.name} should have been pruned as LRU')
        self.assertIn('removed 8 least-recently-modified entries', result.stdout)
        self.assertIn('after: 58.0% used', result.stdout)

    def test_busy_lock_skips_without_deleting(self):
        old = self.entry('old.tgz', age_seconds=20 * 86400)
        lock_path = self.cache / '.prune.lock'
        with open(lock_path, 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.prune(CACHE_PRUNE_LOCK_WAIT='1')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(old.exists())
        self.assertIn('another prune holds', result.stdout)


class CacheEntryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for tool in ('git', 'make'):
            if shutil.which(tool) is None:
                raise unittest.SkipTest(f'{tool} is not installed')
        cls.temp = tempfile.TemporaryDirectory(prefix='dpkg-cache-io-')
        cls.tree = Path(cls.temp.name) / 'tree'
        run(['git', 'worktree', 'add', '--detach', '--quiet', str(cls.tree), 'HEAD'], ROOT)
        diff = run(['git', 'diff', '--binary', 'HEAD'], ROOT).stdout
        if diff.strip():
            run(['git', 'apply', '--allow-empty', '-'], cls.tree, input=diff)
        # slave.mk prepares the slave container's buildinfo at parse time; this
        # is not a slave container.
        (cls.tree / 'scripts/prepare_slave_container_buildinfo.sh').write_text('#!/bin/bash\nexit 0\n')
        (cls.tree / '.platform').write_text('vs\n')
        (cls.tree / '.arch').write_text('amd64\n')

    @classmethod
    def tearDownClass(cls):
        try:
            run(['git', 'worktree', 'remove', '--force', str(cls.tree)], ROOT)
        except subprocess.CalledProcessError:
            shutil.rmtree(cls.tree, ignore_errors=True)
            subprocess.run(['git', 'worktree', 'prune'], cwd=ROOT)
        cls.temp.cleanup()

    def setUp(self):
        self.work = Path(self.temp.name) / self._testMethodName
        self.src = self.work / 'src'
        self.cache = self.work / 'cache'
        self.bin = self.work / 'bin'
        for path in (self.src, self.cache, self.bin):
            path.mkdir(parents=True, exist_ok=True)
        self.source = self.src / 'rwcache-test.deb'
        self.source.write_bytes(b'fake deb payload\n')
        # sudo is absent in the test environment; the recipe only uses it to
        # chmod the cache entry.
        (self.bin / 'sudo').write_text('#!/bin/sh\nexec "$@"\n')
        (self.bin / 'sudo').chmod(0o755)
        self.debs = self.tree / 'target/debs/trixie'
        self.debs.mkdir(parents=True, exist_ok=True)
        for path in self.debs.glob('rwcache-test.deb*'):
            path.unlink()

    def make(self):
        cmd = ['make', '-f', 'slave.mk', '--no-print-directory',
               'PLATFORM=vs', 'PLATFORM_ARCH=amd64', 'BLDENV=trixie',
               'SLAVE_BASE_TAG=test', 'SONIC_DPKG_CACHE_METHOD=rwcache',
               'SONIC_BUILD_QUIETER=1', 'INSHOOKS=',
               f'SONIC_DPKG_CACHE_DIR={self.cache}',
               f'SONIC_DPKG_CACHE_SOURCE={self.cache}',
               'SONIC_COPY_DEBS=rwcache-test.deb',
               f'rwcache-test.deb_PATH={self.src}',
               'rwcache-test.deb_CACHE_MODE=GIT_CONTENT_SHA',
               TARGET]
        env = dict(GIT_ENV, PATH=f'{self.bin}:{os.environ["PATH"]}')
        return subprocess.run(cmd, cwd=self.tree, text=True, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def target(self):
        return self.tree / TARGET

    def cache_entries(self):
        return list(self.cache.glob('*.tgz'))

    def assert_valid_entry(self, path):
        with tarfile.open(path, 'r:gz') as archive:
            self.assertIn(TARGET, archive.getnames())

    def test_save_is_atomic_and_corrupt_load_is_a_miss(self):
        result = self.make()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        entries = self.cache_entries()
        self.assertEqual(len(entries), 1, list(self.cache.iterdir()))
        entry = entries[0]
        self.assert_valid_entry(entry)
        self.assertEqual(self.target().read_bytes(), self.source.read_bytes())
        self.assertEqual(list(self.cache.glob('.*.tmp')), [], 'save left a temporary archive behind')

        entry.write_bytes(b'not a gzip archive\n')
        self.target().unlink()
        result = self.make()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('[ CACHE::CORRUPT ]', result.stderr)
        entries = self.cache_entries()
        self.assertEqual(len(entries), 1, list(self.cache.iterdir()))
        self.assert_valid_entry(entries[0])
        self.assertEqual(self.target().read_bytes(), self.source.read_bytes())
        self.assertEqual(list(self.cache.glob('.*.tmp')), [], 'load/rebuild left a temporary archive behind')

    def test_failed_save_removes_partial_archive(self):
        (self.bin / 'tar').write_text('''#!/bin/bash
if [[ " $* " == *" -mczvf "* ]]; then
    for arg in "$@"; do
        case "$arg" in
            */.rwcache-test.deb-*.tmp) printf 'partial archive\\n' > "$arg" ;;
        esac
    done
    echo 'simulated tar failure' >&2
    exit 1
fi
exec /bin/tar "$@"
''')
        (self.bin / 'tar').chmod(0o755)
        result = self.make()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.cache_entries(), [], 'a failed save must not publish an entry')
        leftovers = [p for p in self.cache.iterdir() if p.name.endswith('.tmp')]
        self.assertEqual(leftovers, [], 'a failed save must remove its temporary archive')
        log = self.target().with_name(self.target().name + '.log').read_text()
        self.assertIn('[ CACHE::SAVE-FAILED ]', log)


if __name__ == '__main__':
    unittest.main()
