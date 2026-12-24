"""Regression tests for direct, constructor-independent Questone 2 label reads."""

import binascii
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import struct
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/questone2_hwsku_label'
INIT = Path(__file__).resolve().parents[2] / 'debian/platform-modules-questone2.init'


def load_label_module():
    loader = importlib.machinery.SourceFileLoader('questone2_hwsku_label', str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def tlv_image(label=b'R1N25A', include_label=True, product_name=b'Questone-II'):
    # Keep the four public TLVs distinct so a test cannot accidentally pass by
    # reading Product Name instead of Label Revision.
    fields = [
        (0x21, product_name),
        (0x22, b'PN-TEST-001'),
    ]
    if include_label:
        fields.append((0x27, label))
    fields.append((0x28, b'x86_64-cel_questone_2-r0'))
    payload = b''.join(bytes((code, len(value))) + value for code, value in fields)
    # total_length counts the bytes after the header, including the CRC TLV.
    body = b'TlvInfo\x00\x01' + struct.pack('>H', len(payload) + 6) + payload
    crc_input = body + b'\xfe\x04'
    crc = binascii.crc32(crc_input) & 0xffffffff
    return crc_input + struct.pack('>I', crc)


def write_image(path, image):
    path.write_bytes(image)
    return path


def run_init(monkeypatch, tmp_path, image):
    platform = tmp_path / 'platform'
    platform.mkdir(exist_ok=True)
    for name in ('Questone_2', 'Questone_2A'):
        (platform / name).mkdir(exist_ok=True)
        for filename in ('platform.json', 'platform_components.json', 'custom_led.bin'):
            (platform / name / filename).write_text(name)

    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir(exist_ok=True)
    # A pristine baseline has no reader at all.  Only install a missing fake
    # command; when comparing against the fixed tree this remains the real
    # standalone script and never a second implementation of its behavior.
    if not os.path.lexists(bin_dir / 'questone2_hwsku_label'):
        if SCRIPT.exists():
            (bin_dir / 'questone2_hwsku_label').symlink_to(SCRIPT)
        else:
            # Model the baseline's single failed command lookup without copying
            # the new reader into the pristine tree.  The retry here is zero in
            # the tests, so this command fails exactly as the old decode path.
            (bin_dir / 'questone2_hwsku_label').write_text('#!/bin/sh\nexit 1\n')
            (bin_dir / 'questone2_hwsku_label').chmod(0o755)
    for command in ('modprobe', 'ipmitool', 'decode-syseeprom'):
        command_path = bin_dir / command
        command_path.write_text('#!/bin/sh\nexit 1\n' if command == 'decode-syseeprom' else '#!/bin/sh\nexit 0\n')
        command_path.chmod(0o755)
    if os.environ.get('FAIL_ALL_LINK_COMMANDS') == '1':
        (bin_dir / 'ln').write_text('#!/bin/sh\nexit 1\n')
        (bin_dir / 'ln').chmod(0o755)
    monkeypatch.setenv('PATH', str(bin_dir) + os.pathsep + os.environ['PATH'])
    monkeypatch.setenv('QUESTONE2_PLATFORM_PATH', str(platform))
    monkeypatch.setenv('QUESTONE2_EEPROM_PATH', str(image))
    monkeypatch.setenv('QUESTONE2_RETRY_SECONDS', '0')
    # The old init has a fixed platform path. Redirect only that path so the
    # same test can exercise the unmodified old and new selection logic.
    init = tmp_path / 'platform-modules-questone2.init'
    init.write_text(INIT.read_text().replace(
        '/usr/share/sonic/device/x86_64-cel_questone_2-r0', str(platform)))
    result = subprocess.run(['bash', str(init), 'start'], text=True, capture_output=True)
    return result, platform


@pytest.fixture
def label_module():
    return load_label_module()


@pytest.mark.parametrize('label', [b'R1N25A', b'Questone-II', b'Arctica NX4808xxv'])
@pytest.mark.skipif(not SCRIPT.exists(), reason='standalone reader is absent on the baseline')
def test_direct_read_preserves_label_and_does_not_use_ipmi(label_module, tmp_path, label):
    image = write_image(tmp_path / 'eeprom', tlv_image(label))
    assert label_module.read_label(image) == label.decode()


@pytest.mark.skipif(not SCRIPT.exists(), reason='standalone reader is absent on the baseline')
def test_direct_read_rejects_bad_header_and_crc(label_module, tmp_path):
    image = bytearray(tlv_image())
    image[-1] ^= 1
    bad_crc = write_image(tmp_path / 'bad-crc', image)
    with pytest.raises(label_module.EepromReadError):
        label_module.read_label(bad_crc)
    bad_header = write_image(tmp_path / 'bad-header', b'not-an-eeprom')
    with pytest.raises(label_module.EepromReadError):
        label_module.read_label(bad_header)


@pytest.mark.skipif(not SCRIPT.exists(), reason='standalone reader is absent on the baseline')
def test_direct_read_retries_transient_failure(label_module, tmp_path, monkeypatch):
    image = write_image(tmp_path / 'eeprom', tlv_image())
    original = label_module.read_label
    calls = []

    def fail_once(path):
        calls.append(path)
        if len(calls) == 1:
            raise label_module.EepromReadError('not ready')
        return original(path)

    monkeypatch.setattr(label_module, 'read_label', fail_once)
    monkeypatch.setattr(label_module.time, 'sleep', lambda _: None)
    label, error = label_module.read_label_with_retry(image, retry_seconds=1, retry_interval=0)
    assert (label, error) == ('R1N25A', None)
    assert len(calls) == 2


@pytest.mark.skipif(not SCRIPT.exists(), reason='standalone reader is absent on the baseline')
def test_direct_read_retries_device_discovery(label_module, monkeypatch):
    discoveries = iter([None, '/tmp/eeprom'])
    monkeypatch.setattr(label_module, '_find_eeprom', lambda: next(discoveries))
    monkeypatch.setattr(label_module, 'read_label', lambda path: 'R1N25A')
    monkeypatch.setattr(label_module.time, 'sleep', lambda _: None)
    assert label_module.read_label_with_retry(None, retry_seconds=1) == ('R1N25A', None)


@pytest.mark.skipif(not SCRIPT.exists(), reason='standalone reader is absent on the baseline')
def test_direct_read_retry_is_bounded(label_module, tmp_path, monkeypatch):
    missing = tmp_path / 'missing'
    sleeps = []
    monkeypatch.setattr(label_module.time, 'sleep', sleeps.append)
    monkeypatch.setattr(label_module.time, 'monotonic', iter([0, 0, 1, 2, 3]).__next__)
    label, error = label_module.read_label_with_retry(missing, retry_seconds=2, retry_interval=1)
    assert label is None
    assert error
    assert len(sleeps) == 2


@pytest.mark.parametrize('label', [None, b''], ids=['missing', 'empty'])
@pytest.mark.skipif(not SCRIPT.exists(), reason='standalone reader is absent on the baseline')
def test_valid_eeprom_without_label_uses_default_a_without_retry(
        label_module, monkeypatch, tmp_path, label):
    image = write_image(
        tmp_path / 'eeprom', tlv_image(label=label or b'', include_label=label is not None))
    expected_label = label.decode() if label is not None else None
    assert label_module.read_label(image) == expected_label
    monkeypatch.setattr(
        label_module.time, 'monotonic', iter([0, 1]).__next__)

    def unexpected_sleep(_seconds):
        raise AssertionError('a valid EEPROM without a Label Revision must not retry')

    monkeypatch.setattr(label_module.time, 'sleep', unexpected_sleep)
    label, error = label_module.read_label_with_retry(image, retry_seconds=30)
    assert (label, error) == ('', None)
    result, platform = run_init(monkeypatch, tmp_path, image)
    assert result.returncode == 0, result.stderr
    assert (platform / 'default_sku').read_text() == 'Questone_2A t1\n'
    assert os.readlink(platform / 'platform.json') == './Questone_2A/platform.json'


@pytest.mark.parametrize('product_name, label, expected', [
    (b'R1N25A', b'unknown', 'Questone_2A'),
    (b'unknown-product', b'R1N25A', 'Questone_2'),
], ids=['product-name-is-not-label-revision', 'label-revision-overrides-product-name'])
def test_init_uses_label_revision_not_product_name(
        monkeypatch, tmp_path, product_name, label, expected):
    image = write_image(
        tmp_path / 'eeprom', tlv_image(label=label, product_name=product_name))
    result, platform = run_init(monkeypatch, tmp_path, image)
    assert result.returncode == 0, result.stderr
    assert (platform / 'default_sku').read_text() == expected + ' t1\n'
    assert os.readlink(platform / 'platform.json') == './' + expected + '/platform.json'


@pytest.mark.parametrize('label, expected', [
    (b'R1N25A', 'Questone_2'),
    (b'Questone-II', 'Questone_2'),
    (b'Arctica NX4808xxv', 'Questone_2'),
    (b'R1N26A', 'Questone_2'),
    (b'', 'Questone_2A'),
    (b'unknown', 'Questone_2A'),
    (b'\xff\xff', 'Questone_2A'),
])
def test_init_selects_expected_hwsku(monkeypatch, tmp_path, label, expected):
    image = write_image(tmp_path / 'eeprom', tlv_image(label))
    result, platform = run_init(monkeypatch, tmp_path, image)
    assert result.returncode == 0, result.stderr
    assert (platform / 'default_sku').read_text() == expected + ' t1\n'
    assert os.readlink(platform / 'platform.json') == './' + expected + '/platform.json'


def test_read_failure_does_not_publish_or_change_existing_sku(monkeypatch, tmp_path):
    image = tmp_path / 'missing'
    result, platform = run_init(monkeypatch, tmp_path, image)
    assert result.returncode == 0
    assert not (platform / 'default_sku').exists()
    assert not (platform / 'platform.json').exists()
    assert 'HwSKU not selected' in result.stderr

    (platform / 'default_sku').write_text('Questone_2 t1\n')
    (platform / 'platform.json').write_text('existing link placeholder')
    result, platform = run_init(monkeypatch, tmp_path, image)
    assert result.returncode == 0
    assert (platform / 'default_sku').read_text() == 'Questone_2 t1\n'
    assert (platform / 'platform.json').read_text() == 'existing link placeholder'


def test_read_failure_recommends_manual_factory_recovery(monkeypatch, tmp_path):
    result, platform = run_init(monkeypatch, tmp_path, tmp_path / 'missing')
    assert result.returncode == 0
    assert not (platform / 'default_sku').exists()
    assert "config-setup factory" in result.stderr


def test_existing_default_sku_is_never_changed(monkeypatch, tmp_path):
    image = write_image(tmp_path / 'eeprom', tlv_image(b'unknown'))
    result, platform = run_init(monkeypatch, tmp_path, image)
    assert (platform / 'default_sku').read_text() == 'Questone_2A t1\n'
    (platform / 'default_sku').write_text('Questone_2 t1\n')
    result, platform = run_init(monkeypatch, tmp_path, image)
    assert (platform / 'default_sku').read_text() == 'Questone_2 t1\n'


def test_empty_default_sku_is_selected_again(monkeypatch, tmp_path):
    image = write_image(tmp_path / 'eeprom', tlv_image(b'R1N25A'))
    (tmp_path / 'platform').mkdir()
    (tmp_path / 'platform' / 'default_sku').write_text('')
    result, platform = run_init(monkeypatch, tmp_path, image)
    assert result.returncode == 0, result.stderr
    assert (platform / 'default_sku').read_text() == 'Questone_2 t1\n'


def test_link_failure_does_not_write_default_sku(monkeypatch, tmp_path):
    image = write_image(tmp_path / 'eeprom', tlv_image(b'unknown'))
    monkeypatch.setenv('FAIL_ALL_LINK_COMMANDS', '1')
    result, platform = run_init(monkeypatch, tmp_path, image)
    assert result.returncode == 0
    assert not (platform / 'default_sku').exists()
    assert 'Could not publish HwSKU' in result.stderr


def test_constructor_tolerates_non_hex_ipmi_reply(monkeypatch):
    """The constructor must not parse an IPMI error as a temperature."""
    import importlib
    import sys
    from types import ModuleType, SimpleNamespace

    class ThermalBase:
        pass

    platform = ModuleType('sonic_platform')
    platform.__path__ = [str(Path(__file__).resolve().parents[1] / 'sonic_platform')]
    stubs = {
        'sonic_platform': platform,
        'sonic_platform_base.thermal_base': SimpleNamespace(ThermalBase=ThermalBase),
        'sonic_py_common.device_info': SimpleNamespace(
            get_platform_and_hwsku=lambda: ('x86_64-cel_questone_2-r0', 'Questone_2')),
    }
    with monkeypatch.context() as context:
        for name, module in stubs.items():
            context.setitem(sys.modules, name, module)
        # A successful IPMI command can still return an error string while
        # the BMC is starting.  It must not escape from Thermal.__init__.
        replies = iter([(0, ' Get'), (0, ' 28'), (1, ' 28')])
        context.setattr(subprocess, 'getstatusoutput', lambda _cmd: next(replies))
        thermal = importlib.import_module('sonic_platform.thermal').Thermal(0)
        assert thermal.get_minimum_recorded() == 'N/A'
        assert thermal.get_maximum_recorded() == 'N/A'
        # The later valid reading must replace, not compare with, the sentinel
        # left by the failed constructor read.
        assert thermal.get_temperature() == 40.0
        assert thermal.get_minimum_recorded() == 40.0
        assert thermal.get_maximum_recorded() == 40.0
