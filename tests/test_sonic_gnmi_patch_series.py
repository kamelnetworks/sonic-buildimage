"""Check the sonic-gnmi quilt series (src/sonic-gnmi.patch) and .pc exclusion (#231).

slave.mk applies src/<module>.patch/series with `quilt push -a`, which leaves
.pc/<patch>/... backup files in the source tree during the build (including
empty .go backups for newly created files). This test applies the sonic-gnmi
series in order to `git archive` of the pinned submodule with patch(1) and no
fuzz, verifies Makefile's GO_FILES find expression excludes ./.pc/* (and
actually excludes .pc/ files when executed), and checks every checked-out
src/*.patch/series target whose Makefile globs *.go excludes .pc.

Run with: python3 -m pytest tests/test_sonic_gnmi_patch_series.py
"""
import io
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PATCH_DIR = ROOT / 'src/sonic-gnmi.patch'
SUBMODULE = ROOT / 'src/sonic-gnmi'
PC_EXCLUDE_PATCH = '0004-exclude-quilt-pc-from-go-files.patch'
AUTHZ_PATCH = '0005-gnmi-permission-denied-for-readonly-rpcs.patch'

GO_FILES_SHELL_RE = re.compile(r'^GO_FILES\s*:?=\s*\$\(shell\s+(.+)\)\s*$', re.MULTILINE)
FIND_GO_LINE_RE = re.compile(r'find\s+.*\*\.go')


def run(cmd, cwd, **kwargs):
    return subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, check=True, **kwargs)


def read_series(patch_dir):
    return [line.split('#', 1)[0].strip()
            for line in (patch_dir / 'series').read_text().splitlines()
            if line.split('#', 1)[0].strip()]


def parse_touched_files(patch_path):
    return re.findall(r'^diff --git a/(\S+) b/\1$', patch_path.read_text(), re.MULTILINE)


def export_git_archive(submodule, dest):
    archive = subprocess.run(
        ['git', 'archive', '--format=tar', 'HEAD'],
        cwd=submodule, capture_output=True, check=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(dest, filter='data')


def apply_series_with_patch(patch_dir, series, tree, create_pc_backups=False):
    """Apply patch series in order with patch(1) --fuzz=0, as quilt does.

    When create_pc_backups is True, also record quilt-style .pc/<patch>/<file>
    backups before applying each patch (empty files for files a patch creates).
    """
    for name in series:
        patch_path = patch_dir / name
        if create_pc_backups:
            for rel in parse_touched_files(patch_path):
                backup = tree / '.pc' / name / rel
                backup.parent.mkdir(parents=True, exist_ok=True)
                src = tree / rel
                if src.is_file():
                    shutil.copy2(src, backup)
                else:
                    backup.write_bytes(b'')
        run(
            ['patch', '-p1', '--fuzz=0', '--forward', '--batch', '--silent',
             '--no-backup-if-mismatch', '-i', str(patch_path)],
            cwd=tree,
        )


def extract_go_files_find_cmd(makefile_text):
    match = GO_FILES_SHELL_RE.search(makefile_text)
    if not match:
        raise AssertionError('GO_FILES := $(shell ...) not found in Makefile')
    return shlex.split(match.group(1))


class SonicGnmiPatchSeriesTest(unittest.TestCase):
    def test_series_matches_directory(self):
        series = read_series(PATCH_DIR)
        self.assertTrue(series, 'series is empty')
        self.assertIn(PC_EXCLUDE_PATCH, series)
        self.assertIn(AUTHZ_PATCH, series)
        self.assertEqual(len(series), len(set(series)), 'duplicate patch in series')
        patches = sorted(p.name for p in PATCH_DIR.glob('*.patch'))
        self.assertEqual(sorted(series), patches, 'series and *.patch files differ')
        for name in series:
            self.assertTrue(parse_touched_files(PATCH_DIR / name), f'{name} has no diff headers')

    def test_patches_are_in_the_cache_key(self):
        dep = (ROOT / 'rules/telemetry.dep').read_text()
        self.assertIn('DEP_FILES   += $(shell git ls-files $(SPATH).patch/)', dep)

    def test_series_applies_to_pinned_submodule(self):
        if not shutil.which('git'):
            self.skipTest('git not found')
        if not shutil.which('patch'):
            self.skipTest('patch not found')
        if not (SUBMODULE / 'Makefile').is_file():
            self.skipTest(
                f'{SUBMODULE.relative_to(ROOT)} is not checked out '
                '(scripts/run-fork-unit-tests.sh initialises it)'
            )

        pin = run(['git', 'rev-parse', 'HEAD:src/sonic-gnmi'], ROOT).stdout.strip()
        actual = run(['git', 'rev-parse', 'HEAD'], SUBMODULE).stdout.strip()
        self.assertEqual(actual, pin, 'sonic-gnmi checkout differs from the pin')

        series = read_series(PATCH_DIR)
        with tempfile.TemporaryDirectory(prefix='sonic-gnmi-tree-') as tmpdir:
            tree = Path(tmpdir)
            export_git_archive(SUBMODULE, tree)

            # Confirm the unpatched Makefile reproduces #231 when a quilt .pc
            # backup .go file exists.
            unpatched_find = extract_go_files_find_cmd((tree / 'Makefile').read_text())
            probe_backup = tree / '.pc/0001-gnoi-implement-System.Ping.patch/pkg/gnoi/system/ping.go'
            probe_backup.parent.mkdir(parents=True, exist_ok=True)
            probe_backup.write_bytes(b'')
            before_files = run(unpatched_find, tree).stdout.splitlines()
            self.assertIn(
                './.pc/0001-gnoi-implement-System.Ping.patch/pkg/gnoi/system/ping.go',
                before_files,
                'unpatched GO_FILES find did not reproduce .pc/ scan',
            )
            shutil.rmtree(tree / '.pc')

            # Apply the full series in order with patch -p1 --fuzz=0 (and
            # create quilt-equivalent .pc/<patch>/<file> backups, including
            # empty .go files for added files).
            apply_series_with_patch(PATCH_DIR, series, tree, create_pc_backups=True)

            # The read-only authorization patch maps role denials to
            # PermissionDenied and records the certificate identity.
            cert_auth = (tree / 'gnmi_server/clientCertAuth.go').read_text()
            self.assertIn('rc.Auth.User = username', cert_auth)
            server = (tree / 'gnmi_server/server.go').read_text()
            self.assertIn('status.Error(codes.PermissionDenied, err.Error())', server)
            authz_tests = (tree / 'gnmi_server/gnoi_write_authorization_test.go').read_text()
            self.assertIn('TestGNOIReadOnlyPermissionDenied', authz_tests)
            set_tests = (tree / 'gnmi_server/set_bypass_authz_test.go').read_text()
            self.assertIn('wantCode:    codes.PermissionDenied', set_tests)

            # Verify the empty backup for the newly created ping.go exists.
            self.assertTrue(probe_backup.is_file())
            self.assertEqual(probe_backup.stat().st_size, 0)

            makefile_text = (tree / 'Makefile').read_text()
            find_cmd = extract_go_files_find_cmd(makefile_text)
            self.assertIn('./.pc/*', find_cmd, 'GO_FILES must exclude ./.pc/*')

            after_files = run(find_cmd, tree).stdout.splitlines()
            pc_files = [f for f in after_files if '/.pc/' in f or f.startswith('./.pc/')]
            self.assertEqual(pc_files, [], f'GO_FILES still includes .pc backups: {pc_files}')
            self.assertIn('./pkg/gnoi/system/ping.go', after_files)

            # If quilt itself is installed, also verify `quilt push -a` directly.
            if shutil.which('quilt'):
                with tempfile.TemporaryDirectory(prefix='sonic-gnmi-quilt-') as qdir:
                    qtree = Path(qdir)
                    export_git_archive(SUBMODULE, qtree)
                    env = dict(os.environ, QUILT_PATCHES=str(PATCH_DIR))
                    run(['quilt', 'push', '-a'], qtree, env=env)
                    self.assertTrue((qtree / '.pc').is_dir())
                    q_find_cmd = extract_go_files_find_cmd((qtree / 'Makefile').read_text())
                    q_files = run(q_find_cmd, qtree).stdout.splitlines()
                    q_pc_files = [f for f in q_files if '/.pc/' in f or f.startswith('./.pc/')]
                    self.assertEqual(q_pc_files, [], f'quilt push -a leaked .pc files: {q_pc_files}')

    def test_every_patched_module_go_find_excludes_pc(self):
        if not shutil.which('git') or not shutil.which('patch'):
            self.skipTest('git or patch not found')

        checked = 0
        for series_file in sorted((ROOT / 'src').glob('*.patch/series')):
            patch_dir = series_file.parent
            module_dir = ROOT / 'src' / patch_dir.name[:-len('.patch')]
            makefile = module_dir / 'Makefile'
            if not makefile.is_file():
                continue
            series = read_series(patch_dir)
            if not series:
                continue
            checked += 1
            with self.subTest(module=module_dir.name):
                with tempfile.TemporaryDirectory(prefix=f'{module_dir.name}-pc-') as tmpdir:
                    tree = Path(tmpdir)
                    export_git_archive(module_dir, tree)
                    apply_series_with_patch(patch_dir, series, tree)
                    patched_mk = (tree / 'Makefile').read_text()
                    for lineno, line in enumerate(patched_mk.splitlines(), 1):
                        if line.lstrip().startswith('#'):
                            continue
                        if FIND_GO_LINE_RE.search(line):
                            self.assertIn(
                                '.pc',
                                line,
                                f'{module_dir.name}/Makefile:{lineno} globs *.go without excluding .pc: {line}',
                            )
        if checked == 0:
            self.skipTest('no patched src/* modules with a Makefile are checked out')


if __name__ == '__main__':
    unittest.main()
