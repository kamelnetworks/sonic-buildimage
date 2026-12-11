"""The image must install /tmp/cache through a valid systemd-tmpfiles entry."""
import os
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / 'files/build_templates/sonic_debian_extension.j2'


def generate_tmpfiles_entry(tmp_path):
    lines = [line.strip() for line in TEMPLATE.read_text().splitlines()
             if 'sonic-cache.conf' in line]
    assert len(lines) == 1, lines
    command = lines[0]
    assert command.startswith('sudo bash -c '), command

    # Run the exact command the image template runs, with a scratch root.
    target = tmp_path / 'etc' / 'tmpfiles.d'
    target.mkdir(parents=True)
    env = os.environ.copy()
    env['FILESYSTEM_ROOT'] = str(tmp_path)
    subprocess.run(command[len('sudo '):], shell=True, check=True,
                   cwd=tmp_path, env=env)
    return (target / 'sonic-cache.conf').read_text()


def test_generated_sonic_cache_tmpfiles_entry_is_valid(tmp_path):
    entry = generate_tmpfiles_entry(tmp_path)

    assert entry == 'd\t/tmp/cache 1777 root root -\n'
    assert '\\t' not in entry, 'the template wrote a literal backslash-t instead of a tab'

    fields = entry.rstrip('\n').split()
    assert fields == ['d', '/tmp/cache', '1777', 'root', 'root', '-']
    assert fields[0] == 'd'
    assert fields[1] == '/tmp/cache'
    assert fields[2] == '1777'


FINALIZER = ROOT / 'files/image_config/warmboot-finalizer/finalize-warmboot.sh'


def get_restore_permissions_function():
    text = FINALIZER.read_text()
    start = text.index('function restore_counters_permissions()')
    end = text.index('\nfunction ', start + 1)
    return text[start:end]


def test_warm_boot_restores_root_owned_shared_cache(tmp_path):
    text = FINALIZER.read_text()
    assert 'chown -R admin:admin /tmp/cache' not in text
    assert 'chmod 0777' not in text

    cache = tmp_path / 'cache'
    user_1000 = cache / '1000'
    user_1001 = cache / '1001-tag'
    legacy = cache / 'portstat'
    for path in (user_1000 / 'portstat', user_1001 / 'portstat',
                 legacy / '1000', legacy / 'not-a-uid'):
        path.mkdir(parents=True)

    # find -exec runs chown through PATH, so a shim records both direct and
    # recursive ownership changes without needing root in the test.
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    chown = bindir / 'chown'
    chown.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CHOWN_LOG"\n')
    chown.chmod(0o755)
    log = tmp_path / 'chown.log'

    script = tmp_path / 'run.sh'
    script.write_text(
        'set -eu\n' + get_restore_permissions_function() + '\n'
        'restore_counters_permissions "$1"\n')
    env = os.environ.copy()
    env['PATH'] = '{}:{}'.format(bindir, env['PATH'])
    env['CHOWN_LOG'] = str(log)
    subprocess.run(['bash', str(script), str(cache)], check=True,
                   cwd=tmp_path, env=env)

    calls = log.read_text().splitlines()
    assert 'root:root {}'.format(cache) in calls
    assert '-R 1000 {}'.format(user_1000) in calls
    assert '-R 1001 {}'.format(user_1001) in calls
    assert '-R root:root {}'.format(legacy) in calls
    assert not any('not-a-uid' in call for call in calls)
    assert (cache.stat().st_mode & 0o7777) == 0o1777
    for path in (user_1000, user_1001, legacy):
        assert (path.stat().st_mode & 0o7777) == 0o700
        assert (path / 'portstat').exists() or (path / '1000').exists()
