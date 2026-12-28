"""Exercise the rendered SNMP start and wait functions without Docker."""
import os
from pathlib import Path
import subprocess

import jinja2


TEMPLATE = Path(__file__).parents[1] / 'files/build_templates/docker_image_ctl.j2'
RENDERED = jinja2.Environment().from_string(TEMPLATE.read_text()).render(
    docker_container_name='snmp'
)
STUBS = r"""
updateSyslogConf() { :; }
container() { touch "$TRACE/container-wait"; }
sonic-db-cli() {
    case "$2/$3/$4" in
        'HGET/DEVICE_METADATA|localhost/chassis_serial_number') printf '%s' "$EXISTING" ;;
        'HGET/EEPROM_INFO|State/Initialized') printf '%s' "$INITIALIZED" ;;
        'HGET/EEPROM_INFO|Checksum/Valid') printf '%s' "$CHECKSUM" ;;
        'HGET/EEPROM_INFO|0x23/Value') printf '%s' "$CACHED" ;;
        HSET/*|HSETNX/*) printf '%s\n' "$2" "$5" > "$TRACE/published" ;;
        *) return 1 ;;
    esac
}
timeout() {
    printf '%s\n' "$*" >> "$TRACE/reads"
    # The simulated read cannot finish until the container wait has begun.
    for attempt in {1..100}; do
        if [[ -f "$TRACE/container-wait" ]]; then
            printf '%s\n' "$DECODED"
            return "$DECODE_STATUS"
        fi
        sleep 0.01
    done
    touch "$TRACE/blocked"
    return 124
}
decode-syseeprom() {
    printf 'unbounded\n' >> "$TRACE/reads"
    return 1
}
SONIC_DB_CLI=sonic-db-cli
"""


def run_snmp(tmp_path, **settings):
    pre_start = RENDERED[RENDERED.index('function preStartAction()'):
                         RENDERED.index('function postStartAction()')]
    wait_path_start = RENDERED.find('function validChassisSerial()')
    if wait_path_start == -1:
        wait_path_start = RENDERED.index('\nwait() {')
    wait_path = RENDERED[wait_path_start:RENDERED.index('\nstop() {')]
    wait_path = wait_path.replace('/usr/local/bin/container wait', 'container wait')
    env = dict(os.environ, TRACE=str(tmp_path), EXISTING='', INITIALIZED='',
               CHECKSUM='', CACHED='', DECODED='', DECODE_STATUS='0')
    env.update(settings)
    subprocess.run(['bash', '-n'], input=RENDERED, text=True, check=True)
    subprocess.run(
        ['bash', '-c', STUBS + pre_start + wait_path + '''
preStartAction
[[ ! -e "$TRACE/reads" ]] || exit 1
wait
builtin wait
'''],
        env=env, check=True, timeout=5,
    )
    assert (tmp_path / 'container-wait').exists()
    assert not (tmp_path / 'blocked').exists()


def test_uses_existing_serial_without_a_read(tmp_path):
    run_snmp(tmp_path, EXISTING='existing-serial')
    assert not (tmp_path / 'reads').exists()
    assert not (tmp_path / 'published').exists()


def test_uses_validated_eeprom_cache_without_a_read(tmp_path):
    run_snmp(tmp_path, EXISTING='N/A', INITIALIZED='1', CHECKSUM='1', CACHED='cached serial')
    assert not (tmp_path / 'reads').exists()
    assert (tmp_path / 'published').read_text() == 'HSET\ncached serial\n'


def test_reads_once_after_start_and_preserves_spaces(tmp_path):
    run_snmp(tmp_path, INITIALIZED='1', CHECKSUM='0', CACHED='invalid', DECODED='decoded serial')
    assert (tmp_path / 'reads').read_text() == '--kill-after=2s 120s decode-syseeprom -s\n'
    assert (tmp_path / 'published').read_text() == 'HSET\ndecoded serial\n'


def test_timeout_only_sets_a_placeholder_if_absent(tmp_path):
    run_snmp(tmp_path, DECODE_STATUS='124', DECODED='partial')
    assert (tmp_path / 'reads').read_text().count('decode-syseeprom -s') == 1
    assert (tmp_path / 'published').read_text() == 'HSETNX\nN/A\n'


def test_decoder_diagnostic_is_not_published_as_serial(tmp_path):
    run_snmp(tmp_path, DECODED='Failed to read system EEPROM info')
    assert (tmp_path / 'published').read_text() == 'HSETNX\nN/A\n'
