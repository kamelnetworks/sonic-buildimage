"""Exercise Questone 2 reboot cause reporting without platform hardware."""

import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest


class ChassisBase:
    REBOOT_CAUSE_NON_HARDWARE = 'Non-Hardware'
    REBOOT_CAUSE_POWER_LOSS = 'Power Loss'
    REBOOT_CAUSE_WATCHDOG = 'Watchdog'


@pytest.fixture
def chassis(monkeypatch, tmp_path):
    platform = ModuleType('sonic_platform')
    platform.__path__ = [str(Path(__file__).resolve().parents[1] / 'sonic_platform')]
    stubs = {
        'sonic_platform': platform,
        'sonic_platform_base.chassis_base': SimpleNamespace(ChassisBase=ChassisBase),
        'sonic_platform_base.sfp_base': SimpleNamespace(SfpBase=object),
        'sonic_py_common.device_info': SimpleNamespace(
            get_platform_and_hwsku=lambda: ('x86_64-cel_questone_2-r0', 'Questone_2'),
        ),
    }
    cmdline = tmp_path / 'cmdline'
    original = tmp_path / 'host' / 'hw-reboot-cause.txt'
    original.parent.mkdir()
    cached = tmp_path / 'hw-reboot-cause.txt'

    def open_cmdline(path, *args, **kwargs):
        assert path == '/proc/cmdline'
        return cmdline.open(*args, **kwargs)

    with patch.dict(sys.modules, stubs):
        module = importlib.import_module('sonic_platform.chassis')
        helper = importlib.import_module('sonic_platform.helper')
        monkeypatch.setattr(helper, 'open', open_cmdline, raising=False)
        monkeypatch.setattr(module, 'ORG_HW_REBOOT_CAUSE_FILE', str(original))
        monkeypatch.setattr(module, 'TMP_HW_REBOOT_CAUSE_FILE', str(cached))
        device = module.Chassis.__new__(module.Chassis)
        register = {'value': '0x00'}
        device._api_helper = helper.APIHelper()
        monkeypatch.setattr(device._api_helper, 'get_register_value', lambda *_: register['value'])
        yield device, register, cmdline, original, cached


@pytest.mark.parametrize('boot_type', ['warm', 'fast', 'fastfast', 'fast-reboot', 'express'])
def test_kexec_zero_register_is_non_hardware(chassis, boot_type):
    device, _, cmdline, _, _ = chassis
    cmdline.write_text(f'quiet SONIC_BOOT_TYPE={boot_type} ro\n')
    assert device.get_reboot_cause() == (device.REBOOT_CAUSE_NON_HARDWARE, 'Kexec reboot')


@pytest.mark.parametrize('args', ['quiet ro', 'quiet SONIC_BOOT_TYPE=warmish', 'quiet fast-reboot'])
def test_zero_register_without_kexec_token_is_power_loss(chassis, args):
    device, _, cmdline, _, _ = chassis
    cmdline.write_text(args + '\n')
    assert device.get_reboot_cause() == (device.REBOOT_CAUSE_POWER_LOSS, 'Power Cycle Reset')


def test_watchdog_register_keeps_precedence_on_warm_boot(chassis):
    device, register, cmdline, _, _ = chassis
    register['value'] = '0x77'
    cmdline.write_text('quiet SONIC_BOOT_TYPE=warm\n')
    assert device.get_reboot_cause() == (device.REBOOT_CAUSE_WATCHDOG, 'Hardware Watchdog Reset')


def test_unreadable_cmdline_falls_back_to_power_loss(chassis):
    device, _, _, _, _ = chassis
    assert device.get_reboot_cause() == (device.REBOOT_CAUSE_POWER_LOSS, 'Power Cycle Reset')


@pytest.mark.parametrize('args', ['quiet ro', 'quiet SONIC_BOOT_TYPE=warm'])
def test_cold_reboot_file_keeps_precedence(chassis, args):
    device, _, cmdline, original, cached = chassis
    cmdline.write_text(args + '\n')
    reboot_info = 'Reason:system,Time:2026-01-01\n'
    original.write_text(reboot_info)
    expected = (device.REBOOT_CAUSE_NON_HARDWARE, 'System cold reboot')
    assert device.get_reboot_cause() == expected
    assert not original.exists()
    assert cached.read_text() == reboot_info
    assert device.get_reboot_cause() == expected
