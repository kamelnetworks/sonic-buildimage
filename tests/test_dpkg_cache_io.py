"""Bound and atomically write the persistent rwcache artifact cache.

Two things are exercised here, without a build:

  * scripts/prune-dpkg-cache.sh removes entries older than 14 days; when the
    cache filesystem is above 75% full, it frees a byte target computed once
    from df and trims only entries older than six hours. A df whose usage
    never drops therefore cannot make it delete the whole cache. Concurrent
    prunes are serialized with flock, stale temp archives are removed, and the
    script never fails the job.
  * Makefile.cache writes each .tgz under a temporary name and renames it into
    place, removes the temporary file if writing fails, and treats a corrupt
    entry on load as a miss (delete and rebuild). The temp-file trap lives in
    a subshell so it cannot replace a MAKE/DPKG recipe's dpkg-overlay EXIT
    trap.

The cache tests drive the real slave.mk/Makefile.cache rules in a scratch
worktree of this checkout (plus its uncommitted changes), using synthetic
SONIC_COPY_DEBS and SONIC_MAKE_DEBS targets so no package or image is built.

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
if [[ -n ${DF_STATIC_KB:-} ]]; then
    used=$DF_STATIC_KB
else
    used=$(find "$dir" -type f -printf '%s\\n' 2>/dev/null | awk '{s += $1} END {printf "%d", (s + 1023) / 1024}')
    used=$((base + used))
fi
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
        entries = [self.entry(f'entry-{i:02d}.tgz', age_seconds=(10 - i) * 3600 + 7 * 3600,
                              size=4096) for i in range(10)]
        # 10 entries x 4 KiB + 50 KiB baseline = 90% of the fake 100 KiB fs.
        result = self.prune(DF_TOTAL_KB='100', DF_BASE_KB='50')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('before: 90.0% used', result.stdout)
        self.assertTrue(entries[8].exists(), 'the two newest entries must stay')
        self.assertTrue(entries[9].exists(), 'the two newest entries must stay')
        for entry in entries[:8]:
            self.assertFalse(entry.exists(), f'{entry.name} should have been pruned as LRU')
        self.assertIn('trimmed 8 entries older than 6 hours', result.stdout)
        self.assertIn('after: 58.0% used', result.stdout)

    def test_static_df_cannot_make_trim_delete_the_whole_cache(self):
        # df never drops after an unlink (CephFS lag, open deleted files, other
        # data on the PVC). Freeing 20 KiB of the 80 KiB used is enough; the
        # old re-read-df loop would have deleted all 20 entries.
        entries = [self.entry(f'entry-{i:02d}.tgz', age_seconds=86400, size=4096)
                   for i in range(20)]
        result = self.prune(DF_TOTAL_KB='100', DF_STATIC_KB='80')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(sum(path.exists() for path in entries), 15)
        for entry in entries[:5]:
            self.assertFalse(entry.exists(), f'{entry.name} should have been trimmed')
        for entry in entries[5:]:
            self.assertTrue(entry.exists(), f'{entry.name} should have been kept')
        self.assertIn('need to free 20480 bytes', result.stdout)
        self.assertIn('trimmed 5 entries older than 6 hours', result.stdout)
        self.assertIn('after: 80.0% used', result.stdout)

    def test_never_trims_entries_newer_than_six_hours(self):
        entries = [self.entry(f'fresh-{i:02d}.tgz', age_seconds=3600, size=4096)
                   for i in range(10)]
        result = self.prune(DF_TOTAL_KB='100', DF_STATIC_KB='90')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(all(path.exists() for path in entries))
        self.assertIn('trimmed 0 entries older than 6 hours', result.stdout)
        self.assertIn('after: 90.0% used', result.stdout)

    def test_removes_stale_temporary_archives_only(self):
        stale = self.entry('.x.tgz.123.tmp', age_seconds=7 * 3600)
        fresh = self.entry('.y.tgz.456.tmp', age_seconds=3600)
        entry = self.entry('kept.tgz', age_seconds=3600)
        result = self.prune(DF_TOTAL_KB='1000000')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(entry.exists())
        self.assertIn('removed 1 stale temporary archives', result.stdout)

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
        for path in self.debs.glob('rwcache-*.deb*'):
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

    def test_save_keeps_recipe_exit_trap(self):
        # SONIC_MAKE_DEBS/SONIC_DPKG_DEBS first install an EXIT trap that
        # unmounts and removes the dpkg overlay. SAVE_CACHE runs later in the
        # same .ONESHELL recipe, so its temp-file cleanup must not replace it.
        src = self.work / 'make-src'
        src.mkdir()
        (src / 'Makefile').write_text(
            '$(DEST)/rwcache-make-test.deb:\n'
            '\t@mkdir -p $(DEST)\n'
            "\t@printf 'fake make deb\\n' > $@\n")
        dpkgdir = self.work / 'dpkg'
        dpkgdir.mkdir()
        (self.bin / 'sudo').write_text("""#!/bin/sh
case "${1:-}" in
    mount|umount) exit 0 ;;
    *) exec "$@" ;;
esac
""")
        (self.bin / 'sudo').chmod(0o755)
        target = 'target/debs/trixie/rwcache-make-test.deb'
        cmd = ['make', '-f', 'slave.mk', '--no-print-directory',
               'PLATFORM=vs', 'PLATFORM_ARCH=amd64', 'BLDENV=trixie',
               'SLAVE_BASE_TAG=test', 'SONIC_DPKG_CACHE_METHOD=rwcache',
               'SONIC_BUILD_QUIETER=1', 'INSHOOKS=',
               f'SONIC_DPKG_CACHE_DIR={self.cache}',
               f'SONIC_DPKG_CACHE_SOURCE={self.cache}',
               'SONIC_MAKE_DEBS=rwcache-make-test.deb',
               f'rwcache-make-test.deb_SRC_PATH={src}',
               'rwcache-make-test.deb_CACHE_MODE=GIT_CONTENT_SHA',
               f'DPKG_ADMINDIR_PATH={dpkgdir}',
               'SONIC_CONFIG_MAKE_JOBS=1', 'CCACHE_ENV=',
               target]
        env = dict(GIT_ENV, PATH=f'{self.bin}:{os.environ["PATH"]}')
        result = subprocess.run(cmd, cwd=self.tree, text=True, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.tree / target).exists())
        self.assertEqual(list(dpkgdir.iterdir()), [],
                         'the dpkg overlay EXIT trap did not run after SAVE_CACHE')
        self.assertEqual(len(self.cache_entries()), 1)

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
