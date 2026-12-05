"""The ipmitool reply cache in sonic_platform.helper (issue #163).

On the Seastone 2 every platform API attribute is an `ipmitool` subprocess
and one BMC round trip takes 0.3-0.8 s. thermalctld asks the same question
several times per cycle, so with ~130 round trips a cycle took 45-50 s,
over its 30 s budget. The helper now answers read-only ipmitool commands
from a short-lived per-process cache. These tests pin down what is cached,
for how long, and that writes are never cached and invalidate the cache.

They reuse the stubs and the fake BMC of test_ipmi_text.py and run without
hardware or SONiC packages.
"""

import subprocess
import threading
import time
from unittest.mock import patch

import pytest

from test_ipmi_text import (CPLD_CMD, FAN_LED_CMD, FRU_PART_CMD, FRU_SERIAL_CMD,
                            PRESENCE_CMD, PSU_STATUS_CMD, SENSOR_READ_CMD,
                            SENSOR_THRESH_CMD, SPEED_CMD, SYS_LED_CMD, FakeIpmitool,
                            chassis_module, fan_module, helper, psu_module,
                            thermal_module)


class Clock:
    """A monotonic clock the tests move by hand."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def bmc():
    fake = FakeIpmitool()
    fake.clock = Clock()
    reset_sensor_state()
    with patch.object(subprocess, 'getstatusoutput', fake), \
            patch.object(subprocess, 'Popen', fake.popen), \
            patch.object(helper.time, 'monotonic', fake.clock), \
            patch.object(helper, '_direct_ipmi', None), \
            patch.object(helper, '_sensor_executor', lambda worker: worker()):
        yield fake
    reset_sensor_state()


def reset_sensor_state():
    """Forget every cache and snapshot field, including in-flight flags."""
    helper.clear_cache()
    helper._sensor_scan_running = False
    helper._sensor_next_scan = 0.0


def api():
    return helper.APIHelper()


# ------------------------------------------------------------ the cache

def test_repeated_read_hits_the_bmc_once(bmc):
    bmc.responses[PRESENCE_CMD.format(0)] = ' 00'
    for _ in range(3):
        assert api().run_command(PRESENCE_CMD.format(0)) == (True, ' 00')
    assert bmc.calls == [PRESENCE_CMD.format(0)]


def test_cache_key_ignores_case_and_spacing(bmc):
    # thermal.py reads PSU 1's temperature as 0x2D 0x0D, psu.py as 0x2D 0x0d.
    bmc.responses['ipmitool raw 0x04 0x2D 0x0D'] = ' 1e c0 00 00'
    assert api().ipmi_raw('0x04', '0x2D 0x0D') == (True, ' 1e c0 00 00')
    assert api().ipmi_raw('0x04', '0x2D 0x0d') == (True, ' 1e c0 00 00')
    assert api().run_command('ipmitool  raw 0x04 0x2d 0x0d') == (True, ' 1e c0 00 00')
    assert len(bmc.calls) == 1


def test_reading_expires_after_the_read_ttl(bmc):
    bmc.responses[SPEED_CMD.format('0x81')] = ' 46 c0 00 00'
    assert api().run_command(SPEED_CMD.format('0x81')) == (True, ' 46 c0 00 00')
    bmc.responses[SPEED_CMD.format('0x81')] = ' 50 c0 00 00'
    bmc.clock.advance(helper.CACHE_TTL_READ - 1)
    assert api().run_command(SPEED_CMD.format('0x81')) == (True, ' 46 c0 00 00')
    bmc.clock.advance(2)
    assert api().run_command(SPEED_CMD.format('0x81')) == (True, ' 50 c0 00 00')
    assert len(bmc.calls) == 2


@pytest.mark.parametrize('cmd', (SENSOR_THRESH_CMD.format('0x01'),))
def test_thresholds_are_static(bmc, cmd):
    bmc.responses[cmd] = ' something'
    assert api().run_command(cmd) == (True, ' something')
    bmc.clock.advance(helper.CACHE_TTL_READ + 1)
    assert api().run_command(cmd) == (True, ' something')
    assert len(bmc.calls) == 1
    bmc.clock.advance(helper.CACHE_TTL_STATIC)
    assert api().run_command(cmd) == (True, ' something')
    assert len(bmc.calls) == 2


def test_static_ttl_outlives_a_thermalctld_cycle():
    assert helper.CACHE_TTL_STATIC > 60 >= helper.CACHE_TTL_READ


def test_a_failure_is_retried_after_the_read_ttl(bmc):
    # No reply configured: the fake fails like a BMC that doesn't answer.
    assert api().run_command(FRU_PART_CMD.format(5)) == (False, '')
    assert api().run_command(FRU_PART_CMD.format(5)) == (False, '')
    assert len(bmc.calls) == 1
    bmc.clock.advance(helper.CACHE_TTL_READ + 1)
    bmc.responses[FRU_PART_CMD.format(5)] = ' Board Part Number     : R1241-F0001-01'
    assert api().run_command(FRU_PART_CMD.format(5)) == (True, ' Board Part Number     : R1241-F0001-01')
    assert len(bmc.calls) == 2


def test_led_writes_are_never_cached(bmc):
    fan = fan_module.Fan(1, 0)
    rear = fan_module.Fan(1, 1)
    led_cmd = FAN_LED_CMD.format(fan._fan_led_offset)
    bmc.responses[led_cmd] = ' 01'
    # Front and rear fans of the same drawer share one LED read per cycle.
    assert fan.get_status_led() == 'amber'
    assert rear.get_status_led() == 'amber'
    set_cmd = fan_module.IPMI_SET_STATUS_LED.format(fan._fan_led_offset, 2)
    bmc.responses[set_cmd] = ''
    assert fan.drawer_set_status_led('green') is True
    assert fan.drawer_set_status_led('green') is True
    # Writing the drawer LED invalidates its cached read immediately.
    bmc.responses[led_cmd] = ' 02'
    assert fan.get_status_led() == 'green'
    assert bmc.calls == [led_cmd, set_cmd, set_cmd, led_cmd]
    # External fan LED changes become visible after CACHE_TTL_READ.
    bmc.clock.advance(helper.CACHE_TTL_READ)
    bmc.responses[led_cmd] = ' 00'
    assert fan.get_status_led() == 'off'
    assert bmc.calls == [led_cmd, set_cmd, set_cmd, led_cmd, led_cmd]


def test_system_led_is_fresh_and_threshold_writes_drop_the_cache(bmc):
    chassis = chassis_module.Chassis.__new__(chassis_module.Chassis)
    chassis._api_helper = api()
    bmc.responses[SYS_LED_CMD] = ' 10'
    assert chassis.get_status_led() == 'green'
    set_cmd = chassis_module.IPMI_SET_SYS_STATUS_LED.format('0x20')
    bmc.responses[set_cmd] = ''
    assert chassis.set_status_led('amber') is True
    bmc.responses[SYS_LED_CMD] = ' 20'
    assert chassis.get_status_led() == 'amber'

    bmc.responses[SENSOR_READ_CMD.format('0x01')] = ' 1c c0 00 00'
    bmc.responses[SENSOR_THRESH_CMD.format('0x01')] = ' 38 00 00 00 3a 3f 46'
    thermal = thermal_module.Thermal(0)
    assert thermal.get_high_threshold() == 58.0
    bmc.responses["ipmitool sensor thresh 'Base_Temp_U5' unc 60.0"] = ''
    assert thermal.set_high_threshold(60.0) is True
    bmc.responses[SENSOR_THRESH_CMD.format('0x01')] = ' 38 00 00 00 3c 3f 46'
    assert thermal.get_high_threshold() == 60.0


@pytest.mark.parametrize('write', (
    'ipmitool raw 0x3a 0x0a 4 2',
    'ipmitool raw 0x3a 0x0c 0x00 0x03 0x62 0x20',
))
def test_led_writes_preserve_unrelated_fresh_readings(bmc, write):
    presence = PRESENCE_CMD.format(0)
    fru = 'ipmitool fru list 5'
    bmc.responses.update({presence: ' 00', fru: ' Board Serial : A', write: ''})
    assert api().run_command(presence) == (True, ' 00')
    assert api().run_command(fru) == (True, ' Board Serial : A')
    assert api().run_command(write) == (True, '')
    assert api().run_command(presence) == (True, ' 00')
    assert api().run_command(fru) == (True, ' Board Serial : A')
    assert bmc.calls == [presence, fru, write]
    bmc.clock.advance(3)
    bmc.responses.update({presence: ' 01', fru: ' Board Serial : B'})
    assert api().run_command(presence) == (True, ' 01')
    assert api().run_command(fru) == (True, ' Board Serial : B')


@pytest.mark.parametrize('write', (
    'ipmitool raw 0x3a 0x0a 4 3',
    'ipmitool raw 0x3a 0x0a 4 2 extra',
    'ipmitool raw 0x3a 0x0c 0x00 0x03 0x61 0x20',
))
def test_unknown_writes_still_invalidate_readings(bmc, write):
    cmd = PRESENCE_CMD.format(0)
    bmc.responses.update({cmd: ' 00', write: ''})
    api().run_command(cmd)
    api().run_command(write)
    bmc.responses[cmd] = ' 01'
    assert api().run_command(cmd) == (True, ' 01')


def test_unknown_ipmitool_commands_are_not_cached(bmc):
    cmd = "ipmitool mc info | grep 'Firmware Revision'"
    bmc.responses[cmd] = ' Firmware Revision         : 0.60'
    api().run_command(cmd)
    api().run_command(cmd)
    assert bmc.calls == [cmd, cmd]


def test_other_commands_pass_through_without_touching_the_cache(bmc):
    bmc.responses[PRESENCE_CMD.format(0)] = ' 00'
    bmc.responses['cat /sys/class/dmi/id/bios_version'] = 'v1'
    api().run_command(PRESENCE_CMD.format(0))
    api().run_command('cat /sys/class/dmi/id/bios_version')
    api().run_command('cat /sys/class/dmi/id/bios_version')
    api().run_command(PRESENCE_CMD.format(0))
    assert bmc.calls == [PRESENCE_CMD.format(0), 'cat /sys/class/dmi/id/bios_version',
                         'cat /sys/class/dmi/id/bios_version']


def test_cache_can_be_switched_off(bmc):
    bmc.responses[PRESENCE_CMD.format(0)] = ' 00'
    with patch.object(helper, 'CACHE_TTLS', ()):
        api().run_command(PRESENCE_CMD.format(0))
        api().run_command(PRESENCE_CMD.format(0))
    assert len(bmc.calls) == 2


def test_clear_cache(bmc):
    bmc.responses[PRESENCE_CMD.format(0)] = ' 00'
    api().run_command(PRESENCE_CMD.format(0))
    helper.clear_cache()
    api().run_command(PRESENCE_CMD.format(0))
    assert len(bmc.calls) == 2


# ------------------------------------- what thermalctld costs per cycle

def test_fan_refresh_is_one_round_trip_per_attribute(bmc):
    """thermalctld's _refresh_fan_status reads a fan's presence three times
    and its speed and target four times (get_status, is_under_speed,
    is_over_speed); each attribute must cost one BMC round trip."""
    fan = fan_module.Fan(0, 0)
    bmc.responses[PRESENCE_CMD.format(0)] = ' 00'
    bmc.responses[SPEED_CMD.format(fan._fan_sid_offset)] = ' 46 c0 00 00'
    bmc.responses[CPLD_CMD.format(fan._fan_speed_offset)] = ' 80'
    bmc.responses[CPLD_CMD.format(fan._fan_dir_offset)] = ' 08'
    assert fan.get_presence() is True
    assert fan.get_speed() == 45
    assert fan.get_target_speed() == 50
    assert fan.get_speed() == 45 and fan.get_target_speed() == 50   # is_under_speed
    assert fan.get_speed() == 45 and fan.get_target_speed() == 50   # is_over_speed
    assert fan.get_status() is True
    assert fan.get_direction() == 'intake'
    assert fan.get_presence() is True
    assert len(bmc.calls) == 4
    assert len(set(bmc.calls)) == 4


def test_thermal_refresh_is_two_round_trips(bmc):
    bmc.responses[SENSOR_READ_CMD.format('0x03')] = ' 25 c0 00 00'
    bmc.responses[SENSOR_THRESH_CMD.format('0x03')] = ' 38 00 00 00 4d 50 55'
    thermal = thermal_module.Thermal(2)      # reads the temperature in __init__
    assert thermal.get_presence() is True
    assert thermal.get_temperature() == 37.0
    assert thermal.get_high_threshold() == 77.0
    assert thermal.get_high_critical_threshold() == 80.0
    assert thermal.get_status() is True
    assert sorted(bmc.calls) == sorted([SENSOR_READ_CMD.format('0x03'), SENSOR_THRESH_CMD.format('0x03')])


def test_psu_status_is_one_round_trip(bmc):
    psu = psu_module.Psu(0)
    bmc.responses[PSU_STATUS_CMD.format('0x72')] = ' 00 c0 01 00'
    assert psu.get_presence() is True
    assert psu.get_status() is True
    assert psu.get_powergood_status() is True
    assert psu.get_status_led() == 'green'
    assert bmc.calls == [PSU_STATUS_CMD.format('0x72')]


def test_drawer_fru_is_cached_across_polls_until_presence_changes(bmc):
    fan = fan_module.Fan(1, 0)
    presence = PRESENCE_CMD.format(fan._fan_status_offset)
    bmc.responses[presence] = ' 00'
    bmc.responses[FRU_PART_CMD.format(fan._fan_fru_offset)] = ' Board Part Number     : R1241-F0001-01'
    bmc.responses[FRU_SERIAL_CMD.format(fan._fan_fru_offset)] = ' Board Serial          : R1241F0001012A0021'
    assert fan.get_presence() is True
    for _ in range(3):      # three thermalctld cycles with unchanged presence
        assert fan.get_model() == 'R1241-F0001-01'
        assert fan.get_serial() == 'R1241F0001012A0021'
        bmc.clock.advance(60)
    fru_calls = [c for c in bmc.calls if c.startswith('ipmitool fru ')]
    assert len(fru_calls) == 1
    # Removing and replacing the drawer invalidates its FRU immediately.
    bmc.responses[presence] = ' 01'
    assert fan.get_presence() is False
    bmc.clock.advance(3)
    bmc.responses[presence] = ' 00'
    bmc.responses[FRU_PART_CMD.format(fan._fan_fru_offset)] = ' Board Part Number     : R1241-F0001-02'
    bmc.responses[FRU_SERIAL_CMD.format(fan._fan_fru_offset)] = ' Board Serial          : R1241F0001012A0099'
    assert fan.get_presence() is True
    assert fan.get_model() == 'R1241-F0001-02'
    assert fan.get_serial() == 'R1241F0001012A0099'
    fru_calls = [c for c in bmc.calls if c.startswith('ipmitool fru ')]
    assert len(fru_calls) == 2


def test_psu_replacement_refreshes_direction_on_presence_change_or_static_ttl(bmc):
    fan = fan_module.Fan(0, 0, is_psu_fan=True, psu_index=0)
    psu = psu_module.Psu(0)
    status_cmd = PSU_STATUS_CMD.format('0x72')
    cmd = fan_module.IPMI_GET_PSU_MODEL.format(fan_module.PSU_FRU_BASE)
    bmc.responses[status_cmd] = ' 00 c0 01 00'
    bmc.responses[cmd] = ' Product Name : PSU B'
    assert psu.get_presence() is True
    assert fan.get_direction() == 'intake'
    # Unchanged presence across polls keeps FRU cached.
    bmc.clock.advance(3)
    assert psu.get_presence() is True
    assert fan.get_direction() == 'intake'
    assert [c for c in bmc.calls if c.startswith('ipmitool fru ')] == ['ipmitool fru list 3']
    # Presence drop + re-insertion invalidates PSU 1's FRU immediately.
    bmc.clock.advance(3)
    bmc.responses[status_cmd] = ' 00 c0 00 00'
    assert psu.get_presence() is False
    bmc.clock.advance(3)
    bmc.responses[status_cmd] = ' 00 c0 01 00'
    bmc.responses[cmd] = ' Product Name : PSU F'
    assert psu.get_presence() is True
    assert fan.get_direction() == 'exhaust'
    # Even without a sampled presence drop, FRU still expires after CACHE_TTL_STATIC.
    bmc.responses[cmd] = ' Product Name : PSU B'
    bmc.clock.advance(helper.CACHE_TTL_STATIC)
    assert fan.get_direction() == 'intake'


def test_observed_removal_invalidates_newer_fru_reply(bmc):
    presence = PRESENCE_CMD.format(0)
    fru = FRU_PART_CMD.format(5)
    bmc.responses[presence] = ' 00'
    api().run_command(presence)
    bmc.clock.advance(2)
    bmc.responses[fru] = ' Board Part Number : old unit'
    api().run_command(fru)
    bmc.clock.advance(1)
    bmc.responses[presence] = ' 01'
    api().run_command(presence)
    bmc.responses[fru] = ' Board Part Number : replacement'
    assert api().run_command(fru) == (True, ' Board Part Number : replacement')


def test_fru_fields_share_one_record_without_extending_freshness(bmc):
    record = 'ipmitool fru list 5'
    bmc.responses[record] = (' Board Part Number : MODEL-A\n'
                             ' Board Serial : SERIAL-A')
    fan = fan_module.Fan(0, 0)
    assert fan.get_model() == 'MODEL-A'
    bmc.clock.advance(helper.CACHE_TTL_STATIC - 1)
    assert fan.get_serial() == 'SERIAL-A'
    assert bmc.calls == [record]
    bmc.responses[record] = (' Board Part Number : MODEL-B\n'
                             ' Board Serial : SERIAL-B')
    bmc.clock.advance(1)
    assert fan.get_serial() == 'SERIAL-B'
    assert fan.get_model() == 'MODEL-B'
    assert bmc.calls == [record, record]


def test_fallback_fru_refresh_spreads_fan_frus_across_cycles(bmc):
    """Without /dev/ipmi0, the 300 s expiry of four fan FRUs must not fork four
    ipmitool processes inside one thermalctld cycle (#214 1 s peak)."""
    frus = ['ipmitool fru list {}'.format(fru_id) for fru_id in range(5, 9)]
    for fru in frus:
        bmc.responses[fru] = ' Board Serial : ' + fru.rsplit(' ', 1)[1]

    # Cold start: every record is read once.
    for fru in frus:
        assert api().run_command(fru) == (True, bmc.responses[fru])
    assert [c for c in bmc.calls if c.startswith('ipmitool fru ')] == frus

    # After the static TTL, each 60 s thermalctld cycle refreshes exactly one
    # fan FRU. The other expired records are served stale for one more cycle.
    refreshed = []
    for cycle in range(4):
        bmc.clock.advance(helper.CACHE_TTL_STATIC if cycle == 0 else 60)
        bmc.calls.clear()
        for fru in frus:
            assert api().run_command(fru) == (True, bmc.responses[fru])
        calls = [c for c in bmc.calls if c.startswith('ipmitool fru ')]
        assert len(calls) == 1
        refreshed.append(calls[0])
    assert refreshed == frus


def test_presence_change_bypasses_fru_refresh_spread(bmc):
    presence = PRESENCE_CMD.format(1)
    first = 'ipmitool fru list 5'
    second = 'ipmitool fru list 6'
    bmc.responses.update({presence: ' 00', first: ' Board Serial : A',
                          second: ' Board Serial : B'})
    assert api().run_command(presence) == (True, ' 00')
    assert api().run_command(first) == (True, ' Board Serial : A')
    assert api().run_command(second) == (True, ' Board Serial : B')

    # Fan 6's presence changes, deleting its record; the spread gate is fresh
    # from fan 5's read but a swap must still be read immediately.
    bmc.clock.advance(helper.CACHE_TTL_READ)
    bmc.responses[presence] = ' 01'
    bmc.responses[second] = ' Board Serial : B-NEW'
    assert api().run_command(presence) == (True, ' 01')
    assert api().run_command(second) == (True, ' Board Serial : B-NEW')


def test_missing_fru_field_does_not_hide_other_fields(bmc):
    bmc.responses['ipmitool fru list 5'] = ' Board Serial : SERIAL-A'
    fan = fan_module.Fan(0, 0)
    assert fan.get_model() == fan_module.NOT_AVAILABLE
    assert fan.get_serial() == 'SERIAL-A'
    assert len(bmc.calls) == 1


def test_fru_record_expiry_starts_before_slow_bmc_read(bmc):
    record = 'ipmitool fru list 5'
    bmc.responses[record] = ' Board Serial : SERIAL-A'
    def slow_read(cmd):
        result = bmc(cmd)
        bmc.clock.advance(2)
        return result
    with patch.object(subprocess, 'getstatusoutput', slow_read):
        assert fan_module.Fan(0, 0).get_serial() == 'SERIAL-A'
        bmc.clock.advance(helper.CACHE_TTL_STATIC - 2)
        bmc.responses[record] = ' Board Serial : SERIAL-B'
        assert fan_module.Fan(0, 0).get_serial() == 'SERIAL-B'
    assert bmc.calls == [record, record]


def test_external_led_write_is_visible_immediately(bmc):
    chassis = chassis_module.Chassis.__new__(chassis_module.Chassis)
    chassis._api_helper = api()
    bmc.responses[SYS_LED_CMD] = ' 10'
    assert chassis.get_status_led() == 'green'
    # No call to this process's write API: another daemon changes the BMC.
    bmc.responses[SYS_LED_CMD] = ' 20'
    assert chassis.get_status_led() == 'amber'


def test_presence_changes_visible_at_next_psud_poll(bmc):
    psu = psu_module.Psu(0)
    cmd = PSU_STATUS_CMD.format('0x72')
    bmc.responses[cmd] = ' 00 c0 01 00'
    assert psu.get_presence()
    bmc.responses[cmd] = ' 00 c0 00 00'
    bmc.clock.advance(3)
    assert not psu.get_presence()


# ------------------------------------------------ bulk sensor reads (#214)
#
# #163 made duplicate reads cheap, but every distinct sensor read was still
# its own ipmitool process (~0.17 s CPU each here). psud polls ten PSU sensors
# per 3 s cycle and thermalctld reads every fan speed and temperature, so pmon
# burned 0.5-1.5 cores. A background `ipmitool exec` batch now serves a burst
# of `raw 0x04 0x2d` reads with actual raw bytes and status words. The older
# SDR snapshot path remains as a fallback for hosts without `exec`.

SDR_CMD = 'stdbuf -oL ipmitool sdr elist'
SDR_PLAIN_CMD = 'ipmitool sdr elist'
PSU_RAW = 'ipmitool raw 0x04 0x2D {}'


def raw_cmd(sensor_id):
    return PSU_RAW.format('0x%02x' % sensor_id)


def sdr_elist(rows):
    return '\n'.join('{:<20} | {:02X}h | ok  |  7.1 | {}'.format(
        name, sensor_id, reading) for name, sensor_id, reading in rows)


# Paired captures: the reply `ipmitool raw 0x04 0x2d <id>` recorded on a
# Seastone 2 and the matching `ipmitool sdr elist` reading.
CAPTURES = [
    (0x01, 'Base_Temp_U5',  ' 1e c0 00 00', '30 degrees C'),
    (0x03, 'Switch_Temp_U1', ' 25 c0 00 00', '37 degrees C'),
    (0x0d, 'PSUL_Temp1',    ' 1e c0 00 00', '30 degrees C'),
    (0x0f, 'PSUL_VOut',     ' 78 c0 00 00', '12.00 Volts'),
    (0x10, 'PSUL_COut',     ' 0a c0 00 00', '3.00 Amps'),
    (0x11, 'PSUL_POut',     ' 0c c0 00 00', '60.00 Watts'),
    (0x17, 'PSUR_Temp1',    ' 23 c0 00 00', '35 degrees C'),
    (0x19, 'PSUR_VOut',     ' 79 c0 00 00', '12.10 Volts'),
    (0x1a, 'PSUR_COut',     ' 14 c0 00 00', '6.00 Amps'),
    (0x1b, 'PSUR_POut',     ' 0f c0 00 00', '75.00 Watts'),
    (0x80, 'Fan1_Rear',     ' 3c c0 00 00', '9000 RPM'),
    (0x81, 'Fan1_Front',    ' 46 c0 00 00', '10500 RPM'),
    (0x8a, 'PSU1_Fan',      ' 5a c0 00 00', '9000 RPM'),
]
CAPTURE_RAW = {sid: raw for sid, _, raw, _ in CAPTURES}


def configure(bmc, captures=CAPTURES):
    rows = []
    for entry in captures:
        if len(entry) == 4:
            sid, name, raw, reading = entry
        else:
            name, sid, reading = entry
            raw = CAPTURE_RAW.get(sid)
        rows.append((name, sid, reading))
        if raw is not None:
            bmc.responses[raw_cmd(sid)] = raw
            bmc.responses[PSU_RAW.format(str(sid))] = raw
            # fan.py spells the netfn/cmd in lower case.
            bmc.responses['ipmitool raw 0x04 0x2d {}'.format(sid)] = raw
    bmc.responses[SDR_CMD] = sdr_elist(rows)


def raw_sensor_calls(bmc):
    return [call for call in bmc.calls
            if call.lower().startswith('ipmitool raw 0x04 0x2d')]


def warm_raw(bmc, captures=CAPTURES):
    for entry in captures:
        sid, raw = entry[0], entry[2] if len(entry) == 4 else CAPTURE_RAW[entry[1]]
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x%02x' % sid) == (True, raw)
    assert helper._sensor_scan_running is False


def warm(bmc, captures=CAPTURES):
    """One full raw pass: every sensor is read and the batch snapshot built."""
    configure(bmc, captures)
    warm_raw(bmc, captures)


def forget_raw_cache():
    """Drop cached raw replies but keep the verified snapshot."""
    helper._cache.clear()


def sdr_fallback_only():
    """Force the exec batch to fail so the SDR fallback path is exercised."""
    return patch.object(helper, '_read_sensor_batch',
                        lambda started: (1, {}))


def test_snapshot_replies_are_identical_to_recorded_raw_reads(bmc):
    warm(bmc)
    forget_raw_cache()
    bmc.calls.clear()
    for sid, _, raw, _ in CAPTURES:
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x%02x' % sid) == (True, raw)
    # Not one subprocess: every answer came from the verified snapshot.
    assert bmc.calls == []


def test_thermal_and_fan_reads_share_one_snapshot(bmc):
    configure(bmc, [
        (0x01, 'Base_Temp_U5', ' 1e c0 00 00', '30 degrees C'),
        (0x03, 'Switch_Temp_U1', ' 25 c0 00 00', '37 degrees C'),
        (0x80, 'Fan1_Rear', ' 3c c0 00 00', '9000 RPM'),
        (0x81, 'Fan1_Front', ' 46 c0 00 00', '10500 RPM'),
    ])
    # First pass: raw reads establish the conversion for each sensor.
    assert thermal_module.Thermal(0).get_temperature() == 30.0    # starts burst
    assert thermal_module.Thermal(2).get_temperature() == 37.0    # triggers scan
    assert fan_module.Fan(0, 1).get_speed() == int((9000.0 / fan_module.MAX_RPM_REAR) * 100)
    assert fan_module.Fan(0, 0).get_speed() == int((10500.0 / fan_module.MAX_RPM_FRONT) * 100)

    forget_raw_cache()
    bmc.calls.clear()
    assert thermal_module.Thermal(0).get_temperature() == 30.0
    assert thermal_module.Thermal(2).get_temperature() == 37.0
    assert fan_module.Fan(0, 1).get_speed() == int((9000.0 / fan_module.MAX_RPM_REAR) * 100)
    assert fan_module.Fan(0, 0).get_speed() == int((10500.0 / fan_module.MAX_RPM_FRONT) * 100)
    assert bmc.calls == []


PSU_READINGS = [
    ('PSUL_Temp1', 0x0d, '30 degrees C'),
    ('PSUL_VOut', 0x0f, '12.00 Volts'),
    ('PSUL_COut', 0x10, '3.00 Amps'),
    ('PSUL_POut', 0x11, '60.00 Watts'),
    ('PSUR_Temp1', 0x17, '35 degrees C'),
    ('PSUR_VOut', 0x19, '12.10 Volts'),
    ('PSUR_COut', 0x1a, '6.00 Amps'),
    ('PSUR_POut', 0x1b, '75.00 Watts'),
]
PSU_RAW_REPLIES = {
    '0x0d': ' 1e c0 00 00', '0x0f': ' 78 c0 00 00',
    '0x10': ' 0a c0 00 00', '0x11': ' 0c c0 00 00',
    '0x17': ' 23 c0 00 00', '0x19': ' 79 c0 00 00',
    '0x1a': ' 14 c0 00 00', '0x1b': ' 0f c0 00 00',
}
PSU_CYCLE_VALUES = [12.0, 3.0, 60.0, 30.0, True, 12.1, 6.0, 75.0, 35.0, True]


def read_psu_cycle():
    """One psud pass: both PSUs, every attribute psud asks for."""
    readings = []
    for index in range(2):
        psu = psu_module.Psu(index)
        readings.append(psu.get_voltage())
        readings.append(psu.get_current())
        readings.append(psu.get_power())
        readings.append(psu.get_temperature())
        readings.append(psu.get_presence())
    return readings


def test_psu_cycle_values_match_and_steady_state_needs_no_raw_analog_reads(bmc):
    configure(bmc, [
        (sid, name, PSU_RAW_REPLIES['0x%02x' % sid], reading)
        for name, sid, reading in PSU_READINGS])
    for key, reply in PSU_RAW_REPLIES.items():
        bmc.responses[PSU_RAW.format(key)] = reply
    bmc.responses[PSU_RAW.format('0x72')] = ' 00 c0 01 00'
    bmc.responses[PSU_RAW.format('0x73')] = ' 00 c0 01 00'

    assert read_psu_cycle() == PSU_CYCLE_VALUES   # first pass: raw + one scan
    assert SDR_CMD not in bmc.calls
    # The first analog read is a lone raw call; the second starts the scan.
    # The exec batch then supplies every analog sensor, so only the two
    # discrete status sensors still need their own raw reads.
    assert raw_sensor_calls(bmc) == [PSU_RAW.format('0x0f'),
                                     PSU_RAW.format('0x10'),
                                     PSU_RAW.format('0x72'),
                                     PSU_RAW.format('0x73')]

    forget_raw_cache()
    bmc.calls.clear()
    assert read_psu_cycle() == PSU_CYCLE_VALUES
    # Only the two discrete status sensors still need a raw event-byte read.
    assert SDR_CMD not in bmc.calls
    assert raw_sensor_calls(bmc) == [PSU_RAW.format('0x72'),
                                     PSU_RAW.format('0x73')]


def test_psud_burst_stays_usable_at_measured_batch_timing(bmc):
    # #214 measured ~39 ms per BMC transaction and a 3.3 s SDR walk. The
    # batch replaces that walk with 29 raw transactions, about 1.13 s, so
    # every psud sensor is still inside its own freshness window when the
    # snapshot is published and for most of the following window too.
    captures = []
    for sid in sorted(helper.SENSOR_SPECS):
        key = '0x%02x' % sid
        raw = PSU_RAW_REPLIES.get(key, ' 1e c0 00 00')
        captures.append((sid, 'Sensor_%02x' % sid, raw, '30 degrees C'))
    configure(bmc, captures)
    bmc.responses[PSU_RAW.format('0x72')] = ' 00 c0 01 00'
    bmc.responses[PSU_RAW.format('0x73')] = ' 00 c0 01 00'
    bmc.scan_transaction_delay = 0.039

    assert read_psu_cycle() == PSU_CYCLE_VALUES
    assert bmc.clock.now == pytest.approx(
        1000.0 + len(helper.SENSOR_SPECS) * 0.039)
    assert SDR_CMD not in bmc.calls

    # The whole psud-sized burst is served from that one scan.
    forget_raw_cache()
    bmc.calls.clear()
    assert read_psu_cycle() == PSU_CYCLE_VALUES
    assert raw_sensor_calls(bmc) == [PSU_RAW.format('0x72'),
                                     PSU_RAW.format('0x73')]

    # Still usable near the end of the oldest line's three-second window.
    bmc.clock.advance(1.8)
    forget_raw_cache()
    bmc.calls.clear()
    assert read_psu_cycle() == PSU_CYCLE_VALUES
    assert raw_sensor_calls(bmc) == [PSU_RAW.format('0x72'),
                                     PSU_RAW.format('0x73')]


def test_lone_sensor_read_stays_one_raw_call(bmc):
    # A one-off `show platform ...` read must not pay for the bulk command.
    bmc.responses[PSU_RAW.format('0x0f')] = ' 78 c0 00 00'
    assert psu_module.Psu(0).get_voltage() == 12.0
    assert bmc.calls == [PSU_RAW.format('0x0f')]


def test_status_sensors_are_never_served_from_the_snapshot(bmc):
    configure(bmc, [
        (0x0f, 'PSUL_VOut', ' 78 c0 00 00', '12.00 Volts'),
        (0x10, 'PSUL_COut', ' 0a c0 00 00', '3.00 Amps'),
    ])
    bmc.responses[SDR_CMD] = sdr_elist([
        ('PSUL_Status', 0x72, 'Presence detected'),
        ('PSUL_VOut', 0x0f, '12.00 Volts'),
        ('PSUL_COut', 0x10, '3.00 Amps'),
    ])
    bmc.responses[PSU_RAW.format('0x72')] = ' 00 c0 01 00'
    psu = psu_module.Psu(0)
    assert psu.get_presence() is True       # raw event byte
    assert psu.get_voltage() == 12.0
    assert psu.get_current() == 3.0
    forget_raw_cache()
    bmc.calls.clear()
    assert psu.get_presence() is True       # still the raw event read
    assert raw_sensor_calls(bmc) == [PSU_RAW.format('0x72')]


# ------------------------------------------------ identity and equivalence

@pytest.mark.parametrize('reading', (
    '150 RPM',      # byte 1 at scale 150 or byte 150 at scale 1
    '22500 RPM',    # byte 150 at scale 150 only (not 150)
))
def test_ambiguous_or_verified_fan_scale_never_guesses(bmc, reading):
    raw = ' 96 c0 00 00' if reading == '22500 RPM' else ' 01 c0 00 00'
    captures = [(0x80, 'Fan1_Rear', raw, reading),
                (0x0f, 'PSUL_VOut', ' 78 c0 00 00', '12.00 Volts')]
    with sdr_fallback_only():
        warm(bmc, captures)
    readings, duplicate = helper._parse_sdr_elist([(sdr_elist(
        [('Fan1_Rear', 0x80, reading)]), bmc.clock.now)])
    byte = helper._sensor_byte(readings[0x80], helper.SENSOR_SPECS[0x80])
    if reading == '150 RPM':
        assert byte is None            # ambiguous: never pick a scale
        assert not duplicate
        forget_raw_cache()
        bmc.calls.clear()
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x80') == (True, raw)
        assert raw_sensor_calls(bmc) == [raw_cmd(0x80)]   # always raw
    else:
        assert byte == 0x96            # unambiguous conversion
        forget_raw_cache()
        bmc.calls.clear()
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x80') == (True, raw)
        assert bmc.calls == []


def test_psu_fan_100_rpm_is_ambiguous_too(bmc):
    reading = '100 RPM'          # byte 1 at scale 100 or byte 100 at scale 1
    assert helper._sensor_byte(
        helper._SdrReading(100.0, 0, 'RPM', 'ok', 0.0),
        helper.SENSOR_SPECS[0x8a]) is None


@pytest.mark.parametrize('reading', (
    'N/A',
    'disabled',
    '-5 degrees C',
    '0x01',
    '12.00 RPM',       # wrong unit for a voltage sensor
    'Presence detected',
))
def test_unavailable_or_mismatched_readings_fall_back(bmc, reading):
    captures = [(0x0f, 'PSUL_VOut', ' 78 c0 00 00', reading),
                (0x10, 'PSUL_COut', ' 0a c0 00 00', '3.00 Amps')]
    with sdr_fallback_only():
        warm(bmc, captures)
        assert 0x0f not in helper._sensor_verified
        forget_raw_cache()
        bmc.calls.clear()
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x0f') == (True, ' 78 c0 00 00')
        assert raw_sensor_calls(bmc) == [raw_cmd(0x0f)]


def test_whole_byte_reading_is_not_trusted_without_a_paired_raw_reply(bmc):
    # 12.00 V is byte 120 on this platform, but in the SDR fallback nothing
    # has proven the BMC's SDR uses that conversion yet.
    captures = [(0x0f, 'PSUL_VOut', ' 78 c0 00 00', '12.00 Volts'),
                (0x10, 'PSUL_COut', ' 0a c0 00 00', '3.00 Amps')]
    with sdr_fallback_only():
        configure(bmc, captures)
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x0f') == (True, ' 78 c0 00 00')
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x10') == (True, ' 0a c0 00 00')
        # Drop the paired raw sample and verification for 0x0f but keep the
        # SDR snapshot: without any fresh actual raw reply it must not serve.
        with helper._sensor_lock:
            helper._sensor_verified.pop(0x0f, None)
            helper._sensor_observations.pop(0x0f, None)
        forget_raw_cache()
        bmc.calls.clear()
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x0f') == (True, ' 78 c0 00 00')
        assert raw_sensor_calls(bmc) == [raw_cmd(0x0f)]   # unverified -> raw


def test_sdr_coefficients_that_disagree_with_raw_are_never_used(bmc):
    # A BMC whose SDR applies different coefficients prints 12.00 V for raw
    # byte 0xf0 (240), not 0x78. The SDR fallback must not trust it.
    captures = [(0x0f, 'PSUL_VOut', ' f0 c0 00 00', '12.00 Volts'),
                (0x10, 'PSUL_COut', ' 0a c0 00 00', '3.00 Amps')]
    with sdr_fallback_only():
        warm(bmc, captures)
        assert 0x0f not in helper._sensor_verified
        forget_raw_cache()
        bmc.calls.clear()
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x0f') == (True, ' f0 c0 00 00')
        assert raw_sensor_calls(bmc) == [raw_cmd(0x0f)]


def test_duplicate_sensor_numbers_are_never_served(bmc):
    captures = [(0x0f, 'PSUL_VOut', ' 78 c0 00 00', '12.00 Volts'),
                (0x10, 'PSUL_COut', ' 0a c0 00 00', '3.00 Amps')]
    with sdr_fallback_only():
        configure(bmc, captures)
        bmc.responses[SDR_CMD] = (
            'PSUL_VOut | 0Fh | ok  |  7.1 | 12.00 Volts\n'
            'PSUL_VOut_copy | 0Fh | ok  |  7.1 | 12.10 Volts\n'
            'PSUL_COut | 10h | ok  |  7.1 | 3.00 Amps')
        warm_raw(bmc, captures)
        assert 0x0f not in helper._sensor_verified
        forget_raw_cache()
        bmc.calls.clear()
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x0f') == (True, ' 78 c0 00 00')
        assert raw_sensor_calls(bmc) == [raw_cmd(0x0f)]


def test_snapshot_is_keyed_by_sensor_number_not_name():
    records = [
        ('No name the platform knows | 01h | ok  |  7.1 | 30 degrees C\n', 1.0),
        ('Fan1_Front | 81h | ok  | 29.2 | 10500 RPM\n', 2.0),
        ('torn line without columns\n', 3.0),
        ('PSUL_Status | 72h | ok  | 10.2 | Presence detected\n', 4.0),
        ('PSUL_VOut | 0Fh | ok  |  7.1 | 12.00 Volts\n', 5.0),
    ]
    readings, duplicate = helper._parse_sdr_elist(records)
    assert set(readings) == {0x01, 0x81, 0x0f}
    assert readings[0x01].value == 30.0 and readings[0x01].stamp == 1.0
    assert readings[0x81].value == 10500.0
    assert readings[0x0f].value == 12.0 and readings[0x0f].decimals == 2
    assert duplicate == set()


def test_unscalable_snapshot_reading_falls_back_to_raw(bmc):
    # 12.09 Volts cannot be a whole analog byte on the VOUT scale (0.1 V);
    # the SDR fallback must use the old raw command and keep the old value.
    captures = [(0x0f, 'PSUL_VOut', ' 78 c0 00 00', '12.09 Volts'),
                (0x10, 'PSUL_COut', ' 0a c0 00 00', '3.00 Amps')]
    with sdr_fallback_only():
        configure(bmc, captures)
        psu = psu_module.Psu(0)
        assert psu.get_current() == 3.0     # first sensor, raw
        assert psu.get_voltage() == 12.0    # bulk triggered, unusable -> raw
        assert bmc.calls.count(SDR_CMD) == 1
        assert raw_sensor_calls(bmc) == [PSU_RAW.format('0x10'),
                                         PSU_RAW.format('0x0f')]


def test_snapshot_failure_keeps_na_behaviour(bmc):
    # No `sdr elist` and no raw reply: every reader still returns N/A/False
    # and never raises, as #143/PR #158 require.
    psu = psu_module.Psu(0)
    assert psu.get_voltage() == 'N/A'
    assert psu.get_current() == 'N/A'
    assert psu.get_power() == 'N/A'
    assert psu.get_temperature() == 'N/A'
    assert psu.get_presence() is False
    assert psu.get_status() is False
    assert psu.get_status_led() == 'N/A'
    # One failed bulk read, and raw fallbacks stay immediate afterwards.
    assert bmc.calls.count(SDR_CMD) == 1


def test_clear_cache_drops_the_snapshot_and_verification(bmc):
    warm(bmc)
    forget_raw_cache()
    bmc.calls.clear()
    assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x0f') == (True, ' 78 c0 00 00')
    assert bmc.calls == []
    helper.clear_cache()
    assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x0f') == (True, ' 78 c0 00 00')
    assert bmc.calls == [raw_cmd(0x0f)]


# ------------------------------------------------ freshness and latency

def run_queued_scan(bmc, workers):
    assert len(workers) == 1
    workers.pop(0)()
    assert helper._sensor_scan_running is False


def test_each_reading_is_timestamped_when_it_is_read_not_when_scan_ends(bmc):
    # Four batch lines, 1.2 s apart: the first is 3.6 s old when the scan
    # ends and must not be served; the last one is brand new.
    captures = [
        (0x01, 'Base_Temp_U5', ' 1e c0 00 00', '30 degrees C'),
        (0x0d, 'PSUL_Temp1', ' 1e c0 00 00', '30 degrees C'),
        (0x0f, 'PSUL_VOut', ' 78 c0 00 00', '12.00 Volts'),
        (0x10, 'PSUL_COut', ' 0a c0 00 00', '3.00 Amps'),
    ]
    configure(bmc, captures)
    bmc.scan_transaction_delay = 1.2
    workers = []
    with patch.object(helper, '_sensor_executor', workers.append):
        # The second distinct sensor queues the slow bulk scan.
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x01') == (True, ' 1e c0 00 00')
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x0f') == (True, ' 78 c0 00 00')
        run_queued_scan(bmc, workers)
        assert bmc.clock.now == pytest.approx(1000.0 + 4.8)

        forget_raw_cache()
        bmc.calls.clear()
        # First line (stamp now - 3.6 s) is expired: raw fallback.
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x01') == (True, ' 1e c0 00 00')
        assert raw_sensor_calls(bmc) == [raw_cmd(0x01)]
        # Last line (stamp now) is fresh: served from the batch snapshot.
        bmc.calls.clear()
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x10') == (True, ' 0a c0 00 00')
        assert bmc.calls == []


def test_expiry_starts_at_the_line_timestamp(bmc):
    captures = [
        (0x01, 'Base_Temp_U5', ' 1e c0 00 00', '30 degrees C'),
        (0x0f, 'PSUL_VOut', ' 78 c0 00 00', '12.00 Volts'),
    ]
    with sdr_fallback_only():
        configure(bmc, captures)
        workers = []
        with patch.object(helper, '_sensor_executor', workers.append):
            assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x01') == (True, ' 1e c0 00 00')
            assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x0f') == (True, ' 78 c0 00 00')
            run_queued_scan(bmc, workers)
            forget_raw_cache()
            bmc.clock.advance(helper.SENSOR_SNAPSHOT_TTL - 0.1)
            bmc.calls.clear()
            assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x0f') == (True, ' 78 c0 00 00')
            assert bmc.calls == []
            bmc.clock.advance(0.2)      # now 3.1 s after the line was read
            assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x0f') == (True, ' 78 c0 00 00')
            assert raw_sensor_calls(bmc) == [raw_cmd(0x0f)]


def test_raw_sample_does_not_approve_a_later_snapshot_conversion(bmc):
    # SDR fallback: conversion 2x-10 prints 10 for raw 0x0a and 12 for raw
    # 0x0b. An approval from the first snapshot would answer 0x0c.
    captures = [
        (0x01, 'Base_Temp_U5', ' 0a c0 00 00', '10 degrees C'),
        (0x0f, 'PSUL_VOut', ' 78 c0 00 00', '12.00 Volts'),
    ]
    with sdr_fallback_only():
        warm(bmc, captures)
        bmc.clock.advance(helper.SENSOR_SNAPSHOT_TTL + 1)
        bmc.responses[SDR_CMD] = sdr_elist([
            ('Base_Temp_U5', 0x01, '12 degrees C'),
            ('PSUL_VOut', 0x0f, '12.00 Volts'),
        ])
        bmc.responses[raw_cmd(0x01)] = ' 0b c0 00 00'
        forget_raw_cache()
        bmc.calls.clear()
        # The changed value must not inherit 0x01's old approval/status.
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x01') == (True, ' 0b c0 00 00')
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x0f') == (True, ' 78 c0 00 00')
        forget_raw_cache()
        bmc.calls.clear()
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x01') == (True, ' 0b c0 00 00')
        assert raw_sensor_calls(bmc) == [raw_cmd(0x01)]


def test_plain_fallback_discounts_buffered_lines_from_their_scan_start(bmc):
    # Without stdbuf an early line can sit in the pipe until ipmitool exits.
    # The whole fallback reply is therefore aged from scan start, not from
    # the moment a buffered line finally appears.
    captures = [
        (0x01, 'Base_Temp_U5', ' 0e c0 00 00', '14 degrees C'),
        (0x0f, 'PSUL_VOut', ' 78 c0 00 00', '12.00 Volts'),
        (0x10, 'PSUL_COut', ' 0a c0 00 00', '3.00 Amps'),
        (0x11, 'PSUL_POut', ' 0c c0 00 00', '60.00 Watts'),
    ]
    configure(bmc, captures)
    bmc.popen_returncodes = {SDR_CMD: 127}
    bmc.responses[SDR_PLAIN_CMD] = bmc.responses[SDR_CMD]
    bmc.scan_line_delay = 1.2                 # 4.8 s total, over the TTL
    with patch.object(helper, '_read_sensor_batch', lambda started: (1, {})):
        warm(bmc, captures)
    assert SDR_PLAIN_CMD in bmc.calls
    forget_raw_cache()
    bmc.calls.clear()
    # The last line arrived when the process exited, but it was read at
    # scan start and is already older than the freshness bound.
    assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x11') == (True, ' 0c c0 00 00')
    assert raw_sensor_calls(bmc) == [raw_cmd(0x11)]


def test_raw_fallback_is_not_delayed_by_a_running_scan(bmc):
    configure(bmc)
    workers = []
    with patch.object(helper, '_sensor_executor', workers.append):
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x01') == (True, ' 1e c0 00 00')
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x0f') == (True, ' 78 c0 00 00')
        assert len(workers) == 1        # scan exists but has not run
        started = bmc.clock.now
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x10') == (True, ' 0a c0 00 00')
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x11') == (True, ' 0c c0 00 00')
        # Neither call waited for the scan's clock to move.
        assert bmc.clock.now == started
        assert raw_sensor_calls(bmc) == [raw_cmd(0x01), raw_cmd(0x0f),
                                         raw_cmd(0x10), raw_cmd(0x11)]


def test_raw_fallback_does_not_block_on_a_threaded_scan(bmc):
    configure(bmc)
    bmc.scan_gate = threading.Event()
    executor = lambda worker: threading.Thread(target=worker, daemon=True).start()
    with patch.object(helper, '_sensor_executor', executor):
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x01') == (True, ' 1e c0 00 00')
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x0f') == (True, ' 78 c0 00 00')
        assert helper._sensor_scan_running is True
        started = time.monotonic()
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x10') == (True, ' 0a c0 00 00')
        assert time.monotonic() - started < 0.5
        bmc.scan_gate.set()
        for _ in range(200):
            if not helper._sensor_scan_running:
                break
            time.sleep(0.01)


def test_missing_stdbuf_falls_back_to_plain_sdr_elist(bmc):
    captures = [(0x0f, 'PSUL_VOut', ' 78 c0 00 00', '12.00 Volts'),
                (0x10, 'PSUL_COut', ' 0a c0 00 00', '3.00 Amps')]
    with sdr_fallback_only():
        configure(bmc, captures)
        bmc.popen_returncodes = {SDR_CMD: 127}  # no stdbuf in the container
        bmc.responses[SDR_PLAIN_CMD] = bmc.responses[SDR_CMD]
        warm(bmc, captures)
        assert SDR_CMD in bmc.calls and SDR_PLAIN_CMD in bmc.calls
        forget_raw_cache()
        bmc.calls.clear()
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x0f') == (True, ' 78 c0 00 00')
        assert bmc.calls == []


def test_missing_stdbuf_falls_back_to_plain_exec_batch(bmc):
    captures = [(0x0f, 'PSUL_VOut', ' 78 c0 00 00', '12.00 Volts'),
                (0x10, 'PSUL_COut', ' 0a c0 00 00', '3.00 Amps')]
    configure(bmc, captures)
    bmc.popen_returncodes = {'stdbuf -oL ipmitool exec': 127}
    warm(bmc, captures)
    assert any('stdbuf -oL ipmitool exec' in call for call in bmc.calls)
    forget_raw_cache()
    bmc.calls.clear()
    assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x0f') == (True, ' 78 c0 00 00')
    assert bmc.calls == []


def test_failed_scan_is_retried_after_the_window_not_every_read(bmc):
    # No `sdr elist` reply: the scan fails. Raw fallbacks stay immediate and
    # the bulk read is not restarted on every following sensor read.
    workers = []
    with patch.object(helper, '_sensor_executor', workers.append):
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x0f') == (False, '')
        assert helper.APIHelper().ipmi_raw('0x04', '0x2D 0x10') == (False, '')
        run_queued_scan(bmc, workers)
        assert bmc.calls.count(SDR_CMD) == 1
        started = bmc.clock.now
        for sid in range(0x01, 0x08):
            helper.APIHelper().ipmi_raw('0x04', '0x2D 0x%02x' % sid)
        assert len(workers) == 0        # no retry inside the backoff window
        assert bmc.calls.count(SDR_CMD) == 1
        assert bmc.clock.now == started
    bmc.clock.advance(helper.SENSOR_SNAPSHOT_TTL + 1)
    with patch.object(helper, '_sensor_executor', workers.append):
        helper.APIHelper().ipmi_raw('0x04', '0x2D 0x01')
        helper.APIHelper().ipmi_raw('0x04', '0x2D 0x02')
        assert len(workers) == 1        # retried once the window passed


# ------------------------------------ multi-cycle psud & FRU fork budgets

def _configure_full_psud(bmc):
    captures = []
    for sid in sorted(helper.SENSOR_SPECS):
        key = '0x%02x' % sid
        raw = PSU_RAW_REPLIES.get(key, ' 1e c0 00 00')
        captures.append((sid, 'Sensor_%02x' % sid, raw, '30 degrees C'))
    configure(bmc, captures)
    bmc.responses[PSU_RAW.format('0x72')] = ' 00 c0 01 00'
    bmc.responses[PSU_RAW.format('0x73')] = ' 00 c0 01 00'
    bmc.responses['ipmitool fru print 3'] = (
        ' Product Name          : DPS-550AB-39 B\n'
        ' Product Serial        : PSU1-SER-001')
    bmc.responses['ipmitool fru print 4'] = (
        ' Product Name          : DPS-550AB-39 B\n'
        ' Product Serial        : PSU2-SER-002')


def _read_full_psud_cycle():
    """One full psud poll in psud's real order: presence, FRU, temp/V/I/P per PSU."""
    results = []
    for index in range(2):
        psu = psu_module.Psu(index)
        results.append((
            psu.get_presence(),
            psu.get_status(),
            psu.get_model(),
            psu.get_serial(),
            psu.get_temperature(),
            psu.get_voltage(),
            psu.get_current(),
            psu.get_power(),
        ))
    return results


def test_steady_state_psud_cycles_batch_both_psus_and_cache_fru(bmc):
    """Across consecutive 3-second psud poll cycles with the production
    threaded executor (None) and measured 39 ms/sensor exec timing:
    - Both PSU 1 (0x0d/0f/10/11) and PSU 2 (0x17/19/1a/1b) analog reads are
      served from one `ipmitool exec` per cycle (0 raw analog forks).
    - FRU records (`fru print 3` and `fru print 4`) are read once on startup
      and never forked again during steady-state polls.
    - Total forks per steady-state cycle are exactly 3 (1 exec + 2 status),
      well within the ~1 ipmitool/s target.
    """
    _configure_full_psud(bmc)
    bmc.scan_transaction_delay = 0.039

    expected = [
        (True, True, 'DPS-550AB-39 B', 'PSU1-SER-001', 30.0, 12.0, 3.0, 60.0),
        (True, True, 'DPS-550AB-39 B', 'PSU2-SER-002', 35.0, 12.1, 6.0, 75.0),
    ]

    # Use the real production path (_sensor_executor = None).
    with patch.object(helper, '_sensor_executor', None):
        # Cycle 1 (cold start): seeds FRU and launches the first exec batch.
        assert _read_full_psud_cycle() == expected
        for _ in range(200):
            if not helper._sensor_scan_running:
                break
            time.sleep(0.005)
        assert not helper._sensor_scan_running
        assert [c for c in bmc.calls if c.startswith('ipmitool fru ')] == [
            'ipmitool fru print 3', 'ipmitool fru print 4']

        # Steady-state cycles (15 cycles over ~60 s, 3 s sleep between polls):
        # every cycle must take exactly 3 ipmitool forks (1 exec + 2 status),
        # with 0 PSU1/PSU2 analog raw calls and 0 FRU calls.
        window_start = bmc.clock.now
        total_forks = 0
        cycles = 15
        for _ in range(cycles):
            bmc.clock.advance(3.0)
            bmc.calls.clear()
            assert _read_full_psud_cycle() == expected

            exec_calls = [c for c in bmc.calls if ' ipmitool exec ' in c]
            fru_calls = [c for c in bmc.calls if c.startswith('ipmitool fru ')]
            status_calls = [c for c in raw_sensor_calls(bmc)
                            if c.lower().endswith(('0x72', '0x73'))]
            analog_raw_calls = [c for c in raw_sensor_calls(bmc)
                                if not c.lower().endswith(('0x72', '0x73'))]

            assert len(exec_calls) == 1
            assert analog_raw_calls == []
            assert fru_calls == []
            assert status_calls == [PSU_RAW.format('0x72'), PSU_RAW.format('0x73')]
            assert len(bmc.calls) == 3
            total_forks += len(bmc.calls)

        elapsed = bmc.clock.now - window_start
        # 15 cycles * 3 forks = 45 forks over ~62 s (~0.73 starts/s, < 1.0/s).
        assert total_forks == cycles * 3
        assert total_forks / elapsed < 1.0


def test_psu_presence_change_refreshes_only_changed_psu_fru(bmc):
    """FRU is read once per PSU presence change; replacing PSU 1 refreshes
    FRU 3 on re-insertion without re-reading PSU 2's FRU 4."""
    _configure_full_psud(bmc)

    # Initial poll reads both FRUs once.
    _read_full_psud_cycle()
    assert [c for c in bmc.calls if c.startswith('ipmitool fru ')] == [
        'ipmitool fru print 3', 'ipmitool fru print 4']

    # Steady-state poll: 0 FRU reads.
    bmc.clock.advance(3.5)
    bmc.calls.clear()
    _read_full_psud_cycle()
    assert [c for c in bmc.calls if c.startswith('ipmitool fru ')] == []

    # PSU 1 is removed: its FRU cache is invalidated; PSU 2's FRU stays cached.
    bmc.clock.advance(3.5)
    bmc.calls.clear()
    bmc.responses[PSU_RAW.format('0x72')] = ' 00 c0 00 00'
    psu1 = psu_module.Psu(0)
    psu2 = psu_module.Psu(1)
    assert psu1.get_presence() is False
    assert psu1.get_model() == 'N/A'
    assert psu2.get_presence() is True
    assert psu2.get_model() == 'DPS-550AB-39 B'
    assert [c for c in bmc.calls if c.startswith('ipmitool fru ')] == []

    # Replacement PSU 1 is inserted: FRU 3 is read once; FRU 4 still 0 reads.
    bmc.clock.advance(3.5)
    bmc.calls.clear()
    bmc.responses[PSU_RAW.format('0x72')] = ' 00 c0 01 00'
    bmc.responses['ipmitool fru print 3'] = (
        ' Product Name          : DPS-550AB-39 A\n'
        ' Product Serial        : PSU1-SER-999')
    assert psu1.get_presence() is True
    assert psu1.get_model() == 'DPS-550AB-39 A'
    assert psu1.get_serial() == 'PSU1-SER-999'
    assert psu2.get_presence() is True
    assert psu2.get_model() == 'DPS-550AB-39 B'
    assert [c for c in bmc.calls if c.startswith('ipmitool fru ')] == [
        'ipmitool fru print 3']


def test_missing_sensor_in_exec_batch_does_not_retrigger_batch(bmc):
    """If one sensor fails inside an otherwise healthy exec batch, that sensor
    falls back to a single raw call without re-running the 29-sensor batch."""
    _configure_full_psud(bmc)
    _read_full_psud_cycle()

    # Drop 0x0d from the next exec batch only (raw fallback still succeeds).
    orig_exec_reply = bmc._exec_reply
    def exec_without_0d(cmd):
        out = orig_exec_reply(cmd)
        lines = out.splitlines()
        filtered = []
        skip_next = False
        for line in lines:
            if line.strip() == helper.SENSOR_BATCH_MARKER + '0d':
                skip_next = True
                continue
            if skip_next:
                skip_next = False
                continue
            filtered.append(line)
        return '\n'.join(filtered) + '\n'

    bmc.clock.advance(4.0)
    bmc.calls.clear()
    with patch.object(bmc, '_exec_reply', side_effect=exec_without_0d):
        assert psu_module.Psu(0).get_temperature() == 30.0
        assert psu_module.Psu(0).get_voltage() == 12.0
        assert psu_module.Psu(0).get_current() == 3.0
        assert psu_module.Psu(0).get_power() == 60.0
    exec_calls = [c for c in bmc.calls if ' ipmitool exec ' in c]
    assert len(exec_calls) == 1
    assert raw_sensor_calls(bmc) == [PSU_RAW.format('0x0d')]


def test_steady_state_exec_failure_backs_off_without_blocking_sdr(bmc):
    """If a steady-state exec refresh fails, it does not run the slow SDR walk
    synchronously; it falls back to raw and backs off for SENSOR_SNAPSHOT_TTL."""
    _configure_full_psud(bmc)
    _read_full_psud_cycle()

    bmc.clock.advance(4.0)
    bmc.calls.clear()
    with patch.object(helper, '_read_sensor_batch', lambda started: (1, {})):
        assert psu_module.Psu(0).get_temperature() == 30.0
        assert psu_module.Psu(0).get_voltage() == 12.0
        assert SDR_CMD not in bmc.calls
        assert raw_sensor_calls(bmc) == [PSU_RAW.format('0x0d'),
                                         PSU_RAW.format('0x0f')]


def test_fan_direction_cpld_cached_until_presence_change(bmc):
    """Fan drawer direction CPLD registers (0x41/45/4d/51) stay cached across
    thermalctld cycles and invalidate only for the drawer whose presence changed."""
    fan0 = fan_module.Fan(0, 0)
    fan1 = fan_module.Fan(1, 0)
    pres0 = PRESENCE_CMD.format(fan0._fan_status_offset)
    pres1 = PRESENCE_CMD.format(fan1._fan_status_offset)
    dir0 = CPLD_CMD.format(fan0._fan_dir_offset)
    dir1 = CPLD_CMD.format(fan1._fan_dir_offset)
    bmc.responses.update({pres0: ' 00', pres1: ' 00', dir0: ' 08', dir1: ' 08'})

    assert fan0.get_presence() is True and fan0.get_direction() == 'intake'
    assert fan1.get_presence() is True and fan1.get_direction() == 'intake'

    # Unchanged presence across a 60 s thermalctld cycle reuses both directions
    # without re-reading them (even inside a 0x3a exec batch).
    bmc.clock.advance(60)
    bmc.responses[dir0] = ' 00'
    bmc.responses[dir1] = ' 00'
    assert fan0.get_presence() is True and fan0.get_direction() == 'intake'
    assert fan1.get_presence() is True and fan1.get_direction() == 'intake'

    # Swapping drawer 0 invalidates only drawer 0's direction register;
    # drawer 1's cached direction is untouched even if the mock response changes.
    bmc.clock.advance(helper.CACHE_TTL_READ)
    bmc.responses[pres0] = ' 01'
    assert fan0.get_presence() is False
    bmc.clock.advance(helper.CACHE_TTL_READ)
    bmc.responses[pres0] = ' 00'
    bmc.responses[dir0] = ' 00'
    bmc.responses[dir1] = ' 00'
    assert fan0.get_presence() is True and fan0.get_direction() == 'exhaust'
    assert fan1.get_presence() is True and fan1.get_direction() == 'intake'


def test_fallback_raw3a_batch_collapses_thermalctld_0x3a_forks(bmc):
    """When /dev/ipmi0 is unavailable, thermalctld's 0x3a presence, PWM,
    direction, and fan LED reads batch into one `ipmitool exec` per cycle."""
    for offset in range(6):
        bmc.responses[PRESENCE_CMD.format(offset)] = ' 00'
    for reg in (64, 68, 76, 80):
        bmc.responses[CPLD_CMD.format(reg)] = ' 80'
    for reg in (65, 69, 77, 81):
        bmc.responses[CPLD_CMD.format(reg)] = ' 08'
    for led in range(4, 8):
        bmc.responses[FAN_LED_CMD.format(led)] = ' 02'

    fans = [fan_module.Fan(tray, idx) for tray in range(4) for idx in range(2)]
    psu_fans = [fan_module.Fan(0, 0, is_psu_fan=True, psu_index=i) for i in range(2)]

    def run_0x3a_cycle():
        for f in fans:
            assert f.get_presence() is True
            assert f.get_target_speed() == 50
            assert f.get_direction() == 'intake'
            assert f.get_status_led() == 'green'
        for pf in psu_fans:
            assert pf.get_presence() is True

    # Cycle 1 proves the 0x3a exec batch after the initial burst.
    run_0x3a_cycle()

    # Cycle 2 (steady state, 60 s later): 1 exec batch, 0 individual 0x3a forks.
    bmc.clock.advance(60)
    bmc.calls.clear()
    run_0x3a_cycle()

    exec_calls = [c for c in bmc.calls if ' ipmitool exec ' in c]
    single_3a = [c for c in bmc.calls if c.startswith('ipmitool raw 0x3a ')]
    assert len(exec_calls) == 1
    assert single_3a == []
