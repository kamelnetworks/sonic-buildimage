"""Exercise Questone 2 fan telemetry with the real platform IPMI helper."""

import importlib
from pathlib import Path
import subprocess
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest


class FanBase:
    FAN_DIRECTION_INTAKE = 'intake'
    FAN_DIRECTION_EXHAUST = 'exhaust'


class PsuBase:
    def __init__(self):
        self._fan_list = []

    def get_fan(self, index):
        return self._fan_list[index]


class FanDrawerBase:
    def get_all_fans(self):
        return self._fan_list


class ChassisBase:
    def __init__(self):
        self._fan_list = []
        self._fan_drawer_list = []
        self._psu_list = []

    def get_fan_drawer(self, index):
        return self._fan_drawer_list[index]

    def get_psu(self, index):
        return self._psu_list[index]


@pytest.fixture
def chassis(monkeypatch):
    platform = ModuleType('sonic_platform')
    platform.__path__ = [str(Path(__file__).resolve().parents[1] / 'sonic_platform')]
    stubs = {
        'sonic_platform': platform,
        'sonic_platform_base.fan_base': SimpleNamespace(FanBase=FanBase),
        'sonic_platform_base.psu_base': SimpleNamespace(PsuBase=PsuBase),
        'sonic_platform_base.fan_drawer_base': SimpleNamespace(FanDrawerBase=FanDrawerBase),
        'sonic_platform_base.chassis_base': SimpleNamespace(ChassisBase=ChassisBase),
        'sonic_platform_base.sfp_base': SimpleNamespace(SfpBase=object),
        'sonic_py_common.device_info': SimpleNamespace(
            get_platform_and_hwsku=lambda: ('x86_64-cel_questone_2-r0', 'Questone_2'),
        ),
    }
    replies = {}
    monkeypatch.setattr(subprocess, 'getstatusoutput', replies.__getitem__)
    with patch.dict(sys.modules, stubs):
        chassis_class = importlib.import_module('sonic_platform.chassis').Chassis
        for subsystem in ('eeprom', 'thermals', 'components'):
            monkeypatch.setattr(chassis_class, f'_Chassis__initialize_{subsystem}', lambda self: None)
        yield chassis_class(), replies


@pytest.mark.parametrize(
    'slot, direction_register, direction_reply, direction, front_sid, front_raw, front_speed, '
    'rear_sid, rear_raw, rear_speed',
    [
        (0, 0x41, ' 09', 'intake',  0x81, '3c', 39, 0x80, '34', 38),
        (1, 0x45, ' 01', 'exhaust', 0x83, '40', 41, 0x82, '38', 40),
        (2, 0x4d, ' 09', 'intake',  0x85, '44', 44, 0x84, '3c', 43),
        (3, 0x51, ' 01', 'exhaust', 0x87, '48', 46, 0x86, '42', 48),
    ],
)
def test_drawer_fans(chassis, slot, direction_register, direction_reply, direction,
                     front_sid, front_raw, front_speed, rear_sid, rear_raw, rear_speed):
    platform, replies = chassis
    replies[f'ipmitool raw 0x3a 0x03 0x03 {slot}'] = (0, ' 00')
    replies[f'ipmitool raw 0x3a 0x0c 0x00 0x02 {direction_register}'] = (0, direction_reply)
    replies[f'ipmitool raw 0x3a 0x0c 0x00 0x02 {direction_register - 1}'] = (0, ' 80')
    replies[f'ipmitool raw 0x04 0x2d {front_sid}'] = (0, f' {front_raw} c0 00 00')
    replies[f'ipmitool raw 0x04 0x2d {rear_sid}'] = (0, f' {rear_raw} c0 00 00')

    drawer = platform.get_fan_drawer(slot)
    assert drawer.get_name() == f'Drawer {slot + 1}'
    assert drawer.get_presence() is True
    assert drawer.get_status() is True
    for fan, rotor, speed in zip(drawer.get_all_fans(), ('Front', 'Rear'), (front_speed, rear_speed), strict=True):
        assert fan.get_name() == f'Fan {slot + 1} {rotor}'
        assert fan.get_presence() is True
        assert fan.get_speed() == speed
        assert fan.get_target_speed() == 50
        assert fan.get_direction() == direction
        assert fan.get_status() is True


@pytest.mark.parametrize(
    'slot, presence_id, fan_sid, raw_speed, speed, fru, model, direction, psu_sid',
    [
        (0, 4, 0x8a, '5a', 39, 3, 'PSU-MODEL B  ', 'intake', '0x72'),
        (1, 5, 0x8b, '64', 44, 4, 'PSU-MODEL   ', 'exhaust', '0x73'),
    ],
)
def test_psu_fans(chassis, slot, presence_id, fan_sid, raw_speed, speed, fru, model, direction, psu_sid):
    platform, replies = chassis
    presence_cmd = f'ipmitool raw 0x3a 0x03 0x03 {presence_id}'
    replies[presence_cmd] = (0, ' 00')
    replies[f'ipmitool raw 0x04 0x2d {fan_sid}'] = (0, f' {raw_speed} c0 00 00')
    replies[f"ipmitool fru list {fru} | grep 'Product Name'"] = (0, f' Product Name : {model}')
    replies[f'ipmitool raw 0x04 0x2D {psu_sid}'] = (0, ' 00 c0 01 00')

    psu = platform.get_psu(slot)
    fan = psu.get_fan(0)
    assert fan.get_name() == f'PSU {slot + 1} Fan 1'
    assert fan.get_direction() == direction
    assert fan.get_presence() is True
    assert fan.get_speed() == speed
    assert fan.get_status() is True

    replies[presence_cmd] = (0, ' 01')
    assert psu.get_presence() is True
    assert fan.get_presence() is False
    assert fan.get_status() is False


@pytest.mark.parametrize('reply', [(0, ' 01'), (0, ''), (0, ' 00 01'), (1, ' 00')])
def test_drawer_presence_requires_successful_zero_byte(chassis, reply):
    platform, replies = chassis
    replies['ipmitool raw 0x3a 0x03 0x03 0'] = reply

    drawer = platform.get_fan_drawer(0)
    assert drawer.get_presence() is False
    assert drawer.get_status() is False
    for fan in drawer.get_all_fans():
        assert fan.get_presence() is False


def test_present_fan_with_zero_rpm_is_faulted(chassis):
    platform, replies = chassis
    replies['ipmitool raw 0x3a 0x03 0x03 0'] = (0, ' 00')
    replies['ipmitool raw 0x04 0x2d 129'] = (0, ' 00 c0 00 00')

    fan = platform.get_fan_drawer(0).get_all_fans()[0]
    assert fan.get_presence() is True
    assert fan.get_speed() == 0
    assert fan.get_status() is False
