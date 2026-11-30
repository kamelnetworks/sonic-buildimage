#!/usr/bin/env python

import os
import re
import struct
import subprocess
import time
from mmap import *
from sonic_py_common.device_info import get_platform_and_hwsku

SCALE = 16
BIN_BITS = 8
EMPTY_STRING = ""
HOST_CHK_CMD = "docker > /dev/null 2>&1"

# ipmitool reply cache (kamelnetworks/sonic-buildimage#163)
#
# Every fan, PSU and thermal attribute on this platform is an `ipmitool`
# subprocess, and one BMC round trip over KCS takes 0.3-0.8 s on the
# Seastone 2. thermalctld asks the same question several times per cycle
# (a fan's presence three times, its speed four times, a thermal's
# thresholds twice, the fan FRU every minute) and psud polls every 3 s, so
# the BMC was saturated and a thermalctld cycle took 45-50 s.
#
# Cache duplicate reads only within psud's existing 3-second poll interval.
# FRU data determines airflow as well as inventory: it must expire even if a
# replacement happens between presence polls. LED reads bypass the cache so
# changes made by another process are visible. Thresholds describe BMC sensors.
# LED writes leave unrelated readings intact. Other writes invalidate this
# process's cache only, not other daemon processes.
CACHE_TTL_READ = 3
CACHE_TTL_STATIC = 300
# (lower-cased command prefix, TTL)
CACHE_TTLS = (
    ("ipmitool raw 0x04 0x2d ", CACHE_TTL_READ),         # Get Sensor Reading
    ("ipmitool raw 0x04 0x27 ", CACHE_TTL_STATIC),       # Get Sensor Threshold
    ("ipmitool raw 0x3a 0x03 0x03 ", CACHE_TTL_READ),    # fan / PSU presence
    ("ipmitool raw 0x3a 0x0c 0x00 0x02 0x62", 0),    # system LED
    ("ipmitool raw 0x3a 0x0c 0x00 0x02 ", CACHE_TTL_READ),  # CPLD register read
    ("ipmitool raw 0x3a 0x0b ", 0),         # fan LED
    ("ipmitool fru list ", CACHE_TTL_READ),
    ("ipmitool fru print ", CACHE_TTL_READ),
)
# Bulk sensor snapshot (kamelnetworks/sonic-buildimage#214)
#
# #163 removed duplicate reads, but every remaining distinct sensor read was
# still its own ipmitool process, and on this platform ipmitool startup plus
# the KCS open cost ~0.17 s of CPU per process. psud polls ten PSU sensors per
# 3-second cycle and thermalctld reads every fan speed and temperature once a
# minute, so pmon burned 0.5-1.5 cores on process churn alone.
#
# `ipmitool sdr elist` returns every sensor (number, status and converted
# reading) from one process, so a burst of `raw 0x04 0x2d <id>` reads is served
# from one snapshot. The snapshot reports physical values, while psu.py,
# thermal.py and fan.py read the raw analog byte; both are related by the
# conversion this platform already applies (analog byte * scale), so the byte
# is recovered by inverting that conversion. A converted reading only replaces
# a raw read when it inverts to a whole byte in range; otherwise the read falls
# back to the original raw command, so values and N/A-on-failure behaviour stay
# exactly as before when the BMC scales a sensor differently.
#
# Discrete status sensors carry event bits rather than an analog value and are
# not part of an SDR reading, so they keep their raw read.
SENSOR_SNAPSHOT_CMD = "ipmitool sdr elist"
SENSOR_SNAPSHOT_TTL = CACHE_TTL_READ
_SENSOR_READ = re.compile(
    r'^ipmitool raw 0x04 0x2d (?:0x([0-9a-f]{1,2})|([0-9]{1,3}))$')
_SENSOR_NUMBER = re.compile(r'^\s*(?:0x([0-9a-f]+)|([0-9a-f]+)h|([0-9]+))\s*$')
_FIRST_NUMBER = re.compile(r'[-+]?[0-9]+(?:\.[0-9]+)?')
# sensor number -> physical value of one analog byte (psu.py / thermal.py /
# fan.py formulas). Several candidates cover a BMC that already applies the
# scaling in its SDR; the first one that yields a whole byte wins.
ANALOG_SCALES = {
    0x0d: (1.0,), 0x0e: (1.0,), 0x17: (1.0,), 0x18: (1.0,),  # PSU temps, C
    0x0f: (0.1,), 0x19: (0.1,),                              # VOUT, V
    0x10: (0.3,), 0x1a: (0.3,),                              # COUT, A
    0x11: (5.0,), 0x1b: (5.0,),                              # POUT, W
}
ANALOG_SCALES.update({sid: (1.0,) for sid in
                      (0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07,
                       0x4c, 0x56)})                          # board/ASIC temps
ANALOG_SCALES.update({sid: (150.0, 1.0) for sid in range(0x80, 0x88)})
ANALOG_SCALES.update({sid: (100.0, 1.0) for sid in (0x8a, 0x8b)})  # PSU fans
# A byte recovered from a two-decimal converted reading must be whole.
_RAW_TOLERANCE = 0.02

_cache = {}
_presence_replies = {}
_sensor_snapshot = None
_sensor_pending = None
_FRU_FIELD_COMMAND = re.compile(
    r"^(ipmitool fru (?:list|print) [0-9]+) \| grep "
    r"'(Board Part Number|Board Serial|Product Name|Product Serial)'\s*$")
_FAN_LED_WRITE = re.compile(r'^ipmitool raw 0x3a 0x0a [4-7] [0-2]$')
_SYSTEM_LED_WRITE = re.compile(
    r'^ipmitool raw 0x3a 0x0c 0x00 0x03 0x62 (?:0x10|0x11|0x20|0x33)$')


def clear_cache():
    """Forgets every cached ipmitool reply."""
    _cache.clear()
    _presence_replies.clear()
    _drop_sensor_snapshot()


def _drop_sensor_snapshot():
    global _sensor_snapshot, _sensor_pending
    _sensor_snapshot = None
    _sensor_pending = None


def _sensor_read_id(key):
    """Sensor number of a `raw 0x04 0x2d` read, or None."""
    match = _SENSOR_READ.match(key)
    if not match:
        return None
    hex_id, dec_id = match.groups()
    return int(hex_id, 16) if hex_id else int(dec_id)


def _sensor_number(text):
    match = _SENSOR_NUMBER.match(text.strip().lower())
    if not match:
        return None
    hex_id, suffixed, dec_id = match.groups()
    if hex_id:
        return int(hex_id, 16)
    if suffixed:
        return int(suffixed, 16)
    return int(dec_id)


def _parse_sdr_elist(output):
    """Maps sensor number -> converted reading from `ipmitool sdr elist`."""
    readings = {}
    for line in output.splitlines():
        fields = line.split('|')
        if len(fields) < 5:
            continue
        sensor_id = _sensor_number(fields[1])
        if sensor_id is None:
            continue
        value = _FIRST_NUMBER.search(fields[4])
        if value is not None:
            readings[sensor_id] = float(value.group())
    return readings


def _analog_byte(reading, scales):
    """Recovers the analog byte from a converted SDR reading, or None."""
    if reading is None:
        return None
    for scale in scales:
        raw = reading / scale
        rounded = int(round(raw))
        if 0 <= rounded <= 0xFF and abs(raw - rounded) <= _RAW_TOLERANCE:
            return rounded
    return None


def _snapshot_reply(sensor_id, now):
    """
    Answers one analog sensor read from the bulk snapshot when possible.

    Returns (exit status, output) in the shape of a `raw 0x04 0x2d` reply,
    or None to let the caller issue the original raw command.
    """
    global _sensor_snapshot, _sensor_pending
    scales = ANALOG_SCALES.get(sensor_id)
    if scales is None:
        return None
    snapshot = _sensor_snapshot
    if snapshot is not None and snapshot[0] > now:
        raw = _analog_byte(snapshot[1].get(sensor_id), scales)
        return None if raw is None else (0, " {:02x} c0 00 00".format(raw))
    # No usable snapshot. A single sensor read stays one raw call; the bulk
    # read is only paid for once a second distinct sensor is asked for in
    # this window, which is what the daemon cycles do and a one-off CLI read
    # does not.
    if _sensor_pending is not None and _sensor_pending[0] > now:
        if _sensor_pending[1] == sensor_id:
            return None
    else:
        _sensor_pending = (now + SENSOR_SNAPSHOT_TTL, sensor_id)
        return None
    ret, data = subprocess.getstatusoutput(SENSOR_SNAPSHOT_CMD)
    # Expire from completion: the readings describe the BMC state as it was
    # when the slow bulk command answered.
    finished = time.monotonic()
    readings = _parse_sdr_elist(data) if ret == 0 else {}
    _sensor_snapshot = (finished + SENSOR_SNAPSHOT_TTL, readings)
    _sensor_pending = None
    raw = _analog_byte(readings.get(sensor_id), scales)
    return None if raw is None else (0, " {:02x} c0 00 00".format(raw))


def _observe_presence(key, result):
    # These are the fan presence command and both PSU status sensors.
    if not (key.startswith("ipmitool raw 0x3a 0x03 0x03 ") or
            key in ("ipmitool raw 0x04 0x2d 0x72",
                    "ipmitool raw 0x04 0x2d 0x73")):
        return
    previous = _presence_replies.get(key)
    if previous is not None and previous != result:
        for cached_key in list(_cache):
            if cached_key.startswith("ipmitool fru "):
                del _cache[cached_key]
    _presence_replies[key] = result


def _cache_key_and_ttl(cmd):
    """
    Returns the cache key for a command line and how long its reply may be
    reused: 0 for a command that is not cached, None for an ipmitool command
    that is not known to be read-only.
    """
    key = ' '.join(cmd.split()).lower()
    for prefix, ttl in CACHE_TTLS:
        if key.startswith(prefix):
            return key, ttl
    return key, None if key.startswith('ipmitool ') else 0


def run_ipmitool(cmd):
    """
    Runs an ipmitool command line through the cache.
    Returns:
        (exit status, output) as subprocess.getstatusoutput does.
    """
    # Inventory and airflow consumers select different fields from the same
    # FRU. Cache the record, not each grep pipeline: otherwise model/serial
    # alone read a drawer twice, pushing the rear fan past the freshness TTL.
    # Restrict this to the literal field selectors used by this platform;
    # arbitrary shell commands must retain their original semantics.
    field_command = _FRU_FIELD_COMMAND.fullmatch(cmd)
    if field_command:
        record_cmd, field = field_command.groups()
        ret, data = run_ipmitool(record_cmd)
        if ret:
            return ret, data
        selected = '\n'.join(line for line in data.splitlines() if field in line)
        return (0, selected) if selected else (1, '')

    key, ttl = _cache_key_and_ttl(cmd)
    if ttl is None and not (_FAN_LED_WRITE.fullmatch(key) or
                            _SYSTEM_LED_WRITE.fullmatch(key)):
        # A threshold/power write or an unknown ipmitool command:
        # whatever is cached may describe the state before it.
        _cache.clear()
        _drop_sensor_snapshot()
    # Known LED-only writes do not change sensors or FRU records. In
    # particular, cold thermalctld sets each drawer LED twice; clearing these
    # unrelated readings forces another set of serialized BMC requests.
    # LED reads themselves are uncached, so no stale LED state survives.
    if not ttl:
        return subprocess.getstatusoutput(cmd)

    now = time.monotonic()
    sensor_id = _sensor_read_id(key)
    if sensor_id is not None:
        reply = _snapshot_reply(sensor_id, now)
        if reply is not None:
            return reply
    entry = _cache.get(key)
    if entry is not None and entry[0] > now:
        return entry[1]

    ret, data = subprocess.getstatusoutput(cmd)
    _observe_presence(key, (ret, data.strip()))
    if ret != 0:
        ttl = min(ttl, CACHE_TTL_READ)
    _cache[key] = (now + ttl, (ret, data))
    return ret, data


class APIHelper():

    def __init__(self):
        (self.platform, self.hwsku) = get_platform_and_hwsku()

    def get_register_value(self, getreg_path, register):
        cmd = "echo {1} > {0}; cat {0}".format(getreg_path, register)
        ret, data = subprocess.getstatusoutput(cmd)
        if ret != 0:
            return None
        else:
            return data

    def hex_to_bin(self, ini_string):
        return bin(int(ini_string, SCALE)).zfill(BIN_BITS)

    def is_host(self):
        rv, _ = subprocess.getstatusoutput(HOST_CHK_CMD)
        return (rv == 0)

    def pci_get_value(self, resource, offset):
        status = True
        result = ""
        try:
            fd = os.open(resource, os.O_RDWR)
            mm = mmap(fd, 0)
            mm.seek(int(offset))
            read_data_stream = mm.read(4)
            result = struct.unpack('I', read_data_stream)
        except Exception:
            status = False
        return status, result

    def run_command(self, cmd):
        status = True
        result = ""
        ret, data = run_ipmitool(cmd)
        if ret != 0:
            status = False
        else:
            result = data

        return status, result

    def read_txt_file(self, file_path):
        try:
            with open(file_path, 'r') as fd:
                data = fd.read()
                return data.strip()
        except IOError:
            pass
        return None

    def read_one_line_file(self, file_path):
        try:
            with open(file_path, 'r') as fd:
                data = fd.readline()
                return data.strip()
        except IOError:
            pass
        return None

    def search_file_by_contain(self, directory, search_str, file_start):
        for dirpath, dirnames, files in os.walk(directory):
            for name in files:
                file_path = os.path.join(dirpath, name)
                if name.startswith(file_start) and search_str in self.read_txt_file(file_path):
                    return dirpath
        return None

    def write_file(self, file_path, data):
        try:
            with open(file_path, 'w') as fd:
                fd.write(str(data))
                return True
        except Exception:
            pass
        return False

    def ipmi_raw(self, netfn, cmd):
        status = True
        result = ""
        cmd = "ipmitool raw {} {}".format(str(netfn), str(cmd))
        ret, data = run_ipmitool(cmd)
        if ret != 0:
            status = False
        else:
            result = data

        return status, result

    def ipmi_fru_id(self, id, key=None):
        status = True
        result = ""
        cmd = "ipmitool fru print {}".format(str(
            id)) if not key else "ipmitool fru print {0} | grep '{1}' ".format(str(id), str(key))

        ret, data = run_ipmitool(cmd)
        if ret != 0:
            status = False
        else:
            result = data

        return status, result

    def ipmi_set_ss_thres(self, id, threshold_key, value):
        status = True
        result = ""
        cmd = "ipmitool sensor thresh '{}' {} {}".format(
            str(id), str(threshold_key), str(value))
        ret, data = run_ipmitool(cmd)
        if ret != 0:
            status = False
        else:
            result = data

        return status, result

    def fru_decode_product_serial(self, data):

        if data and data[4] != 00:
            start_product_info = ord(data[4]) * 8
            start_format_version = start_product_info
            start_product_info = start_format_version + 1
            start_product_Lang_code = start_product_info + 1
            start_product_Manu_name = start_product_Lang_code + 1
            start_product_Manu_name_length = ord(data[start_product_Manu_name]) & 0x0F
            start_product_name =  start_product_Manu_name + start_product_Manu_name_length + 1
            start_product_name_length = ord(data[start_product_name]) & 0x0F
            start_product_module_number = start_product_name + start_product_name_length +1
            start_product_module_number_length = ord(data[start_product_module_number]) & 0x0F
            start_product_version = start_product_module_number + start_product_module_number_length +1
            start_product_version_length = ord(data[start_product_version]) & 0x0F
            start_product_serial_number = start_product_version + start_product_version_length +1
            start_product_serial_number_length = ord(data[start_product_serial_number]) & 0x1F
            return data[start_product_serial_number+1:start_product_serial_number+start_product_serial_number_length+1]
        return "N/A"

    def fru_decode_product_model(self, data):
        if data and data[4] != 00:
            start_product_info = ord(data[4]) * 8
            start_format_version = start_product_info
            start_product_info = start_format_version + 1
            start_product_lang_code = start_product_info + 1
            start_product_manu_name = start_product_lang_code + 1
            start_product_manu_name_length = ord(data[start_product_manu_name]) & 0x1F
            start_product_name = start_product_manu_name + start_product_manu_name_length + 1
            start_product_name_length = ord(data[start_product_name]) & 0x1F
            start_product_module_number = start_product_name + start_product_name_length + 1
            start_product_module_number_length = ord(data[start_product_module_number]) & 0x1F
            return data[start_product_module_number + 1: start_product_module_number +start_product_module_number_length + 1]
        return "N/A"
 
    def fru_decode_product_name(self, data):

        if data and data[4] != 00:
            start_product_info = ord(data[4]) * 8
            start_format_version = start_product_info
            start_product_info = start_format_version + 1
            start_product_Lang_code = start_product_info + 1
            start_product_Manu_name = start_product_Lang_code + 1
            start_product_Manu_name_length = ord(data[start_product_Manu_name]) & 0x0F
            start_product_name =  start_product_Manu_name + start_product_Manu_name_length + 1
            start_product_name_length = ord(data[start_product_name]) & 0x0F
            return data[start_product_name+1: start_product_name+start_product_name_length+1]

        return "N/A"

    def read_eeprom_sysfs(self,sys_path,sysfs_file):
        sysfs_path = os.path.join(sys_path, sysfs_file)
        try:
            with open(sysfs_path, mode='rb', buffering=0) as fd:
                data = fd.read(256)
                return data
        except Exception:
            pass
        return None
