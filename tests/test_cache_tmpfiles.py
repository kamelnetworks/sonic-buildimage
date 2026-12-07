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
