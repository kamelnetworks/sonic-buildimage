"""Exercise the Broadcom warm render and the pinned syncd wrapper without Docker."""
from contextlib import redirect_stdout
import copy
from io import StringIO
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock

import pytest

from test_docker_teamd_init import CFGGEN, ROOT, SAMPLE_CONFIG, load_cfggen


BRCM = ROOT / 'platform/broadcom/docker-syncd-brcm'
TEMPLATE = ROOT / 'files/build_templates/swss_vars.j2'
PROFILE_PATHS = (
    'device/celestica/x86_64-cel_questone_2-r0/Questone_2A/sai.profile.j2',
    'device/celestica/x86_64-cel_seastone_2-r0/Seastone_2/sai.profile.j2',
)
SCOPED = ['--db-table', 'DEVICE_METADATA', '--db-table', 'SYSTEM_DEFAULTS']


@pytest.mark.parametrize('profile', PROFILE_PATHS)
@pytest.mark.parametrize('vxlan', [None, 'enable', 'disable'])
def test_combined_scoped_render_matches_existing_separate_renders(tmp_path, profile, vxlan):
    cfggen = load_cfggen()
    profile = ROOT / profile
    original = tmp_path / profile.name
    original.write_text(profile.read_text().split('\n', 1)[1])
    version = tmp_path / 'version.yml'
    version.write_text('asic_type: broadcom\nasic_subtype: broadcom\n')

    config = copy.deepcopy(SAMPLE_CONFIG)
    metadata = config['DEVICE_METADATA']['localhost']
    metadata.update(asic_id='0', switch_type='switch',
                    supporting_bulk_counter_groups=['PORT', 'QUEUE'],
                    enable_per_port_counter_discovery='false', synchronous_mode='disable')
    if vxlan is not None:
        metadata['vxlan_profile'] = vxlan
        config['SYSTEM_DEFAULTS'] = {'swss_zmq': {'status': 'enabled'}}

    def render(args):
        output = StringIO()
        with mock.patch.object(sys, 'argv', [str(CFGGEN), '-d', *args]), redirect_stdout(output):
            cfggen.main()
        return output.getvalue()

    connector = cfggen.ConfigDBPipeConnector
    with mock.patch.object(connector, 'get_config', return_value=config):
        expected_profile = render(['-t', str(original)])
        expected_vars = render(['-y', str(version), '-t', str(TEMPLATE)])

    profile_output = tmp_path / 'rendered-profile'
    vars_output = tmp_path / 'rendered-vars'
    with mock.patch.object(connector, 'get_config', side_effect=AssertionError('full DB read')), \
         mock.patch.object(connector, 'get_table', side_effect=lambda name: config.get(name, {}),
                           create=True) as get_table:
        render([*SCOPED, '-y', str(version), '-t', f'{profile},{profile_output}',
                '-t', f'{TEMPLATE},{vars_output}'])

    assert get_table.call_args_list == [mock.call('DEVICE_METADATA'), mock.call('SYSTEM_DEFAULTS')]
    assert profile_output.read_text() == expected_profile
    assert vars_output.read_text() == expected_vars


@pytest.fixture
def startup(tmp_path):
    name = 'syncd/scripts/syncd_init_common.sh'
    sairedis = ROOT / 'src/sonic-sairedis'
    patch = ROOT / 'src/sonic-sairedis.patch/0004-syncd-limit-warm-startup-config-reads.patch'
    patched = tmp_path / name
    patched.parent.mkdir(parents=True)
    patched.write_bytes((sairedis / name).read_bytes())
    subprocess.run(['git', 'apply', '--whitespace=error', str(patch)], cwd=tmp_path, check=True)
    subprocess.run(['bash', '-n', str(patched)], check=True)
    wrapper = patched.read_text().split('# Retrieve vars from sonic-cfggen.', 1)[1]
    wrapper = '# Retrieve vars from sonic-cfggen.' + wrapper.split('SONIC_ASIC_TYPE=', 1)[0]

    for directory in ('profile', 'hwsku'):
        (tmp_path / directory).mkdir()
    cfggen = tmp_path / 'sonic-cfggen'
    cfggen.write_text(r"""#!/bin/bash
echo "$*" >> "$CALLS"
if [[ "$FAIL_COMBINED" == 1 && "$*" == *"swss_vars.j2,"* ]]; then exit 1; fi
while (( $# )); do
    if [[ "$1" == -t && "$2" == *,* ]]; then
        printf 'rendered\n' > "${2#*,}"
        shift
    fi
    shift
done
printf 'rendered\n'
""")
    cfggen.chmod(0o755)
    replacements = {
        '/var/run/sswsyncd/sswsyncd.socket': tmp_path / 'socket',
        '/usr/share/sonic/hwsku': tmp_path / 'hwsku',
        '/etc/sai.d': tmp_path / 'profile',
        '/proc/cmdline': tmp_path / 'cmdline',
        '/var/warmboot/warm-starting': tmp_path / 'warm-starting',
    }
    start = (BRCM / 'start.sh').read_text()
    for original, replacement in replacements.items():
        start = start.replace(original, str(replacement))
        wrapper = wrapper.replace(original, str(replacement))

    def run(*, boot='warm', opt_in=True, marker=True, fail_combined=False):
        (tmp_path / 'cmdline').write_text(f'BOOT_IMAGE=sonic SONIC_BOOT_TYPE={boot}\n')
        if marker:
            (tmp_path / 'warm-starting').touch()
        profile = '{# syncd: co-render warm startup variables #}\n' if opt_in else ''
        (tmp_path / 'hwsku/sai.profile.j2').write_text(profile)
        env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}",
                   CALLS=str(tmp_path / 'calls'), FAIL_COMBINED='1' if fail_combined else '0',
                   SYNCD_SCOPED_CONFIG_DB='1')
        subprocess.run(['bash', '-c', start], env=env, check=True, capture_output=True)
        cmd = f'SAI_PROFILE_DIR={tmp_path}/profile\nVARS_FILE=swss_vars.j2\n{wrapper}'
        subprocess.run(['bash', '-c', cmd], env=env, check=True, capture_output=True)
        assert not (tmp_path / 'profile/.warm-syncd-vars.json').exists()
        return (tmp_path / 'calls').read_text().splitlines()

    return run


def test_opted_in_warm_profile_and_wrapper_use_one_cfggen(startup):
    calls = startup()
    assert len(calls) == 1
    assert '--db-table DEVICE_METADATA --db-table SYSTEM_DEFAULTS' in calls[0]
    assert 'sai.profile.j2,' in calls[0] and 'swss_vars.j2,' in calls[0]


def test_unmarked_profile_keeps_full_render_and_warm_wrapper_reads_two_tables(startup):
    profile, wrapper = startup(opt_in=False)
    assert '--db-table' not in profile
    assert '--db-table DEVICE_METADATA --db-table SYSTEM_DEFAULTS' in wrapper


@pytest.mark.parametrize('settings', [{'boot': 'cold'}, {'boot': 'fastfast'}, {'marker': False}])
def test_other_boots_keep_both_original_reads(startup, settings):
    assert all('--db-table' not in call for call in startup(**settings))


def test_failed_combined_render_leaves_no_snapshot_and_uses_separate_reads(startup):
    combined, profile, wrapper = startup(fail_combined=True)
    assert 'swss_vars.j2,' in combined
    assert '--db-table' not in profile
    assert '--db-table DEVICE_METADATA --db-table SYSTEM_DEFAULTS' in wrapper
