#!/usr/bin/env python

import os
import re
import shlex
import struct
import subprocess
import tempfile
import threading
import time
from collections import namedtuple
from mmap import *
from sonic_py_common.device_info import get_platform_and_hwsku
from . import ipmi_dev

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
# FRU data and fan drawer direction CPLD registers are static hardware
# identity: cache them for CACHE_TTL_STATIC and invalidate immediately whenever
# a presence/status read observes a change, so steady-state polls never re-read
# FRU or direction while swaps still refresh on presence change (and expire
# even if a swap completes between presence polls). Fan LED reads are cached
# for CACHE_TTL_READ so the two fans and drawer in one thermalctld cycle share
# one read, and any fan LED write immediately invalidates that drawer's cached
# LED read while leaving unrelated readings intact. System LED reads bypass the
# cache so changes made by another process are visible immediately. Thresholds
# describe BMC sensors. Other writes invalidate this process's cache only, not
# other daemon processes.
CACHE_TTL_READ = 3
CACHE_TTL_STATIC = 300
# (lower-cased command prefix, TTL)
CACHE_TTLS = (
    ("ipmitool raw 0x04 0x2d ", CACHE_TTL_READ),         # Get Sensor Reading
    ("ipmitool raw 0x04 0x27 ", CACHE_TTL_STATIC),       # Get Sensor Threshold
    ("ipmitool raw 0x3a 0x03 0x03 ", CACHE_TTL_READ),    # fan / PSU presence
    ("ipmitool raw 0x3a 0x0c 0x00 0x02 0x62", 0),        # system LED
    ("ipmitool raw 0x3a 0x0c 0x00 0x02 ", CACHE_TTL_READ),  # CPLD register read
    ("ipmitool raw 0x3a 0x0b ", CACHE_TTL_READ),         # fan LED
    ("ipmitool fru list ", CACHE_TTL_STATIC),
    ("ipmitool fru print ", CACHE_TTL_STATIC),
)

# Fan drawer CPLD direction registers (0x41, 0x45, 0x4d, 0x51) -> presence
# offset (0..3). Airflow direction is fixed per installed fan drawer.
_FAN_DIR_REG_TO_DRAWER = {0x41: 0, 0x45: 1, 0x4d: 2, 0x51: 3}
_DRAWER_TO_FAN_DIR_REG = {
    drawer: reg for reg, drawer in _FAN_DIR_REG_TO_DRAWER.items()
}

# Fallback batch for `0x3a` LED/CPLD/presence reads when `/dev/ipmi0` is
# unavailable (#214): thermalctld issues up to 18 distinct `0x3a` commands per
# cycle; batching them into one `ipmitool exec` cuts 13-18 forks down to 1.
RAW3A_BATCH_MARKER = 'seastone2-raw3a-'
RAW3A_BATCH_CMDS = (
    ("ipmitool raw 0x3a 0x03 0x03 0", CACHE_TTL_READ),
    ("ipmitool raw 0x3a 0x03 0x03 1", CACHE_TTL_READ),
    ("ipmitool raw 0x3a 0x03 0x03 2", CACHE_TTL_READ),
    ("ipmitool raw 0x3a 0x03 0x03 3", CACHE_TTL_READ),
    ("ipmitool raw 0x3a 0x03 0x03 4", CACHE_TTL_READ),
    ("ipmitool raw 0x3a 0x03 0x03 5", CACHE_TTL_READ),
    ("ipmitool raw 0x3a 0x0c 0x00 0x02 64", CACHE_TTL_READ),
    ("ipmitool raw 0x3a 0x0c 0x00 0x02 68", CACHE_TTL_READ),
    ("ipmitool raw 0x3a 0x0c 0x00 0x02 76", CACHE_TTL_READ),
    ("ipmitool raw 0x3a 0x0c 0x00 0x02 80", CACHE_TTL_READ),
    ("ipmitool raw 0x3a 0x0c 0x00 0x02 65", CACHE_TTL_STATIC),
    ("ipmitool raw 0x3a 0x0c 0x00 0x02 69", CACHE_TTL_STATIC),
    ("ipmitool raw 0x3a 0x0c 0x00 0x02 77", CACHE_TTL_STATIC),
    ("ipmitool raw 0x3a 0x0c 0x00 0x02 81", CACHE_TTL_STATIC),
    ("ipmitool raw 0x3a 0x0b 4", CACHE_TTL_READ),
    ("ipmitool raw 0x3a 0x0b 5", CACHE_TTL_READ),
    ("ipmitool raw 0x3a 0x0b 6", CACHE_TTL_READ),
    ("ipmitool raw 0x3a 0x0b 7", CACHE_TTL_READ),
)
_RAW3A_BATCH_KEYS = frozenset(cmd for cmd, _ in RAW3A_BATCH_CMDS)
_RAW3A_BURST_THRESHOLD = 4
# Bulk sensor snapshot (kamelnetworks/sonic-buildimage#214)
#
# #163 removed duplicate reads, but every remaining distinct sensor read was
# still its own ipmitool process, and on this platform ipmitool startup plus
# the KCS open cost ~0.17 s of CPU per process. psud polls ten PSU sensors per
# 3-second cycle and thermalctld reads every fan speed and temperature once a
# minute, so pmon burned 0.5-1.5 cores on process churn alone.
#
# A burst of `raw 0x04 0x2d <id>` reads is served from one snapshot. The
# normal path gets actual raw bytes and status words from one `ipmitool exec`
# process; `ipmitool sdr elist` remains only as a fallback. psu.py, thermal.py
# and fan.py keep reading the raw analog byte exactly as the original raw
# command returned it.
#
# The normal scan is one `ipmitool exec` process that runs the known analog
# sensors' `raw 0x04 0x2d` commands. Its replies are actual sensor bytes and
# status words, so they are served directly and need no SDR conversion,
# scale or duplicate-number proof. Every line is stamped when it is read:
# a full 29-sensor batch at the measured ~39 ms per transaction takes about
# 1.2 s, which stays inside the three-second window.
#
# An SDR snapshot is only a fallback for hosts where `ipmitool exec` is
# unavailable. SDR conversions are then trusted only for the snapshot in
# which an actual raw reply for the same sensor was observed. Approvals and
# status words are never carried across snapshots (a 2x-10 conversion
# agrees with identity at byte 10 but prints 12 for byte 11). Ambiguous
# scales (a fan at 150 is byte 1 at scale 150 or byte 150 at scale 1),
# duplicate numbers, non-ok/unavailable readings and unit mismatches fall
# back to the original raw command in that fallback path.
#
# The bulk read runs in a background thread and timestamps every line when it
# arrives, not when the scan ends. `stdbuf -oL` keeps ipmitool from block
# buffering its output through a pipe. If stdbuf is missing, plain ipmitool
# output may only be flushed at exit, so the fallback stamps every line at
# scan start instead: an early buffered line can then never be treated as
# fresher than the age bound from scan start. A raw fallback never waits for
# a running or failed scan.
#
# Discrete status sensors carry event bits rather than an analog value and are
# not part of an SDR reading, so they keep their raw read.
SENSOR_SNAPSHOT_CMD = "stdbuf -oL ipmitool sdr elist"
SENSOR_SNAPSHOT_FALLBACK_CMD = "ipmitool sdr elist"
SENSOR_BATCH_MARKER = 'seastone2-sensor-'
SENSOR_SNAPSHOT_TTL = CACHE_TTL_READ
SENSOR_SCAN_TRIGGER_TTL = CACHE_TTL_READ
_SENSOR_READ = re.compile(
    r'^ipmitool raw 0x04 0x2d (?:0x([0-9a-f]{1,2})|([0-9]{1,3}))$')
_SENSOR_NUMBER = re.compile(r'^\s*(?:0x([0-9a-f]+)|([0-9a-f]+)h|([0-9]+))\s*$')
_SDR_READING = re.compile(
    r'^\s*([-+]?[0-9]+)(?:\.([0-9]+))?\s+(\S.*?)\s*$')


def _sensor_spec(scale, unit, *alternatives):
    """Physical value of one analog byte, plus any other plausible scale."""
    return (scale, unit, (scale,) + alternatives)


# sensor number -> (scale, unit, alternative scales). The alternatives are the
# conversions this platform has ever assumed for that sensor; a reading that
# inverts to a whole byte under more than one of them is ambiguous.
SENSOR_SPECS = {}
for _sid in (0x0d, 0x0e, 0x17, 0x18):                  # PSU temps, C
    SENSOR_SPECS[_sid] = _sensor_spec(1.0, 'degrees C')
for _sid in (0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07,
             0x4c, 0x56):                               # board/ASIC temps
    SENSOR_SPECS[_sid] = _sensor_spec(1.0, 'degrees C')
for _sid in (0x0f, 0x19):                               # VOUT, V
    SENSOR_SPECS[_sid] = _sensor_spec(0.1, 'Volts')
for _sid in (0x10, 0x1a):                               # COUT, A
    SENSOR_SPECS[_sid] = _sensor_spec(0.3, 'Amps')
for _sid in (0x11, 0x1b):                               # POUT, W
    SENSOR_SPECS[_sid] = _sensor_spec(5.0, 'Watts')
for _sid in range(0x80, 0x88):                          # front/rear fans
    SENSOR_SPECS[_sid] = _sensor_spec(150.0, 'RPM', 1.0)
for _sid in (0x8a, 0x8b):                               # PSU fans
    SENSOR_SPECS[_sid] = _sensor_spec(100.0, 'RPM', 1.0)
del _sid

_SdrReading = namedtuple('_SdrReading', 'value decimals unit status stamp')
_RawReading = namedtuple('_RawReading', 'byte suffix stamp')
_Snapshot = namedtuple(
    '_Snapshot', 'readings duplicate started finished raw_readings')
_Snapshot.__new__.__defaults__ = (None,)

_cache = {}
_presence_replies = {}
_sensor_lock = threading.Lock()
_sensor_snapshot = None
_sensor_pending = None
_sensor_scan_running = False
_sensor_next_scan = 0.0
_sensor_generation = 0
# sensor number -> (scale, status-byte suffix), valid for one snapshot only
_sensor_verified = {}
# sensor number -> (byte, suffix, stamp, used-by-a-snapshot)
_sensor_observations = {}
# Tests replace this with a synchronous or queued runner; None starts a
# background thread, so callers never wait for the scan.
_sensor_executor = None
_raw3a_burst = {}
_raw3a_proven = False
_raw3a_next_scan = 0.0
_FRU_FIELD_COMMAND = re.compile(
    r"^(ipmitool fru (?:list|print) [0-9]+) \| grep "
    r"'(Board Part Number|Board Serial|Product Name|Product Serial)'\s*$")
_FAN_LED_WRITE = re.compile(r'^ipmitool raw 0x3a 0x0a [4-7] [0-2]$')
_SYSTEM_LED_WRITE = re.compile(
    r'^ipmitool raw 0x3a 0x0c 0x00 0x03 0x62 (?:0x10|0x11|0x20|0x33)$')
# Spread `ipmitool` FRU refreshes (#214)
#
# FRU records are static identity data cached for CACHE_TTL_STATIC, so the four
# fan FRUs expire together and the 300 s refresh used to fork four `ipmitool`
# processes inside one thermalctld cycle. The direct /dev/ipmi0 path refreshes
# them with ioctls, but when that path is unavailable (fallback) at most one
# FRU record is refreshed per FRU_REFRESH_SPREAD seconds: later records keep
# serving their expired value for another cycle instead of forking. A presence
# change deletes the record, so a replaced fan/PSU is still read immediately.
FRU_REFRESH_SPREAD = 10.0
_FRU_RECORD = re.compile(r'^ipmitool fru (?:list|print) [0-9]+$')
_fru_fallback_refreshed_at = 0.0


def clear_cache():
    """Forgets every cached ipmitool reply."""
    global _fru_fallback_refreshed_at
    _cache.clear()
    _presence_replies.clear()
    _fru_fallback_refreshed_at = 0.0
    _drop_sensor_snapshot()
    _drop_raw3a_state()


def _drop_raw3a_state():
    global _raw3a_proven, _raw3a_next_scan
    _raw3a_burst.clear()
    _raw3a_proven = False
    _raw3a_next_scan = 0.0


def _drop_sensor_snapshot():
    global _sensor_snapshot, _sensor_pending, _sensor_generation
    with _sensor_lock:
        _sensor_snapshot = None
        _sensor_pending = None
        _sensor_verified.clear()
        _sensor_observations.clear()
        # A bulk read that started before this point describes the old state.
        _sensor_generation += 1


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


def _tolerance(decimals):
    """Half a unit in the last printed decimal place."""
    return 0.5 * 10 ** -decimals + 1e-9


def _unit_matches(unit, expected):
    unit = unit.strip().lower()
    expected = expected.lower()
    return unit.startswith(expected) or (expected == 'degrees c' and unit == 'c')


def _sensor_byte(reading, spec):
    """
    Recovers the analog byte a converted SDR reading must have come from.

    Returns None unless the reading is an ok, non-negative value with the
    unit and precision this platform's formula produces and exactly one of
    the known scales maps it onto a whole byte in range. Ambiguity is never
    resolved by preferring a scale: the caller falls back to the raw read.
    """
    if reading is None or reading.status != 'ok':
        return None
    scale, expected_unit, alternatives = spec
    if not _unit_matches(reading.unit, expected_unit):
        return None
    if reading.value < 0:
        # The platform formula consumes an unsigned byte; a signed or
        # offset SDR value cannot be proven equivalent by inversion.
        return None
    tolerance = _tolerance(reading.decimals)
    candidates = set()
    for alternative in alternatives:
        raw = reading.value / alternative
        rounded = int(round(raw))
        if 0 <= rounded <= 0xFF and abs(raw - rounded) * alternative <= tolerance:
            candidates.add(rounded)
    return candidates.pop() if len(candidates) == 1 else None


def _format_sensor_reply(byte, suffix):
    reply = " {:02x}".format(byte)
    return reply + (' ' + suffix if suffix else '')


def _parse_sdr_elist(records):
    """
    Parses `ipmitool sdr elist` records, timestamped as each line is read.

    `records` is an iterable of (line, stamp). Returns (readings, duplicate)
    where readings maps a sensor number to _SdrReading and duplicate holds
    sensor numbers that appeared more than once (their identity is unsafe).
    """
    readings = {}
    duplicate = set()
    seen = set()
    for line, stamp in records:
        fields = line.split('|')
        if len(fields) < 5:
            continue
        sensor_id = _sensor_number(fields[1])
        if sensor_id is None:
            continue
        if sensor_id in seen:
            duplicate.add(sensor_id)
            readings.pop(sensor_id, None)
            continue
        seen.add(sensor_id)
        match = _SDR_READING.match(fields[4])
        if match is None:
            # N/A, disabled, 0x.. or a discrete string: not an analog value.
            continue
        whole, fraction, unit = match.groups()
        value = float(whole + ('.' + fraction if fraction else ''))
        readings[sensor_id] = _SdrReading(
            value, len(fraction or ''), unit, fields[2].strip().lower(), stamp)
    return readings, duplicate


def _read_sdr_elist(cmd, fixed_stamp=None):
    """
    Runs a bulk read, stamping each line when it arrives.

    fixed_stamp is used for the plain-ipmitool fallback: without stdbuf the
    pipe may only deliver old lines when the process exits, so the earliest
    defensible time for every line is scan start, never its arrival.
    """
    records = []
    try:
        proc = subprocess.Popen(cmd, shell=True,
                                stdout=subprocess.PIPE,
                                universal_newlines=True, bufsize=1)
    except Exception:
        return 1, records
    try:
        for line in proc.stdout:
            records.append((line, fixed_stamp if fixed_stamp is not None
                            else time.monotonic()))
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        return 1, records
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
    try:
        return proc.wait(), records
    except Exception:
        return 1, records


def _parse_sensor_batch(records):
    """Parses marker-delimited actual raw replies from one exec process."""
    readings = {}
    current = None
    for line, stamp in records:
        text = line.strip()
        if text.startswith(SENSOR_BATCH_MARKER):
            try:
                current = int(text[len(SENSOR_BATCH_MARKER):], 16)
            except ValueError:
                current = None
            continue
        if current is None:
            continue
        parts = text.split()
        try:
            byte = int(parts[0], 16)
        except (IndexError, ValueError):
            current = None
            continue
        if 0 <= byte <= 0xFF:
            readings[current] = _RawReading(
                byte, ' '.join(parts[1:]), stamp)
        current = None
    return readings


def _read_sensor_batch(scan_started):
    """
    Reads every known analog sensor once with one ipmitool process.

    `exec` runs the listed `raw 0x04 0x2d` commands inside a single process,
    so the result is actual raw bytes and status words, not an inverted SDR
    conversion. Echo markers keep the replies paired with sensor numbers.
    """
    path = None
    try:
        fd, path = tempfile.mkstemp(
            prefix='seastone2-sensors-', suffix='.txt')
        with os.fdopen(fd, 'w') as script:
            for sensor_id in sorted(SENSOR_SPECS):
                script.write('echo {}{:02x}\n'.format(
                    SENSOR_BATCH_MARKER, sensor_id))
                script.write('raw 0x04 0x2d 0x{:02x}\n'.format(sensor_id))
        quoted = shlex.quote(path)
        ret, records = _read_sdr_elist(
            'stdbuf -oL ipmitool exec ' + quoted)
        if ret == 127:
            # No stdbuf: exec may flush all raw replies only at exit, so age
            # them from scan start rather than treating the pipe as fresh.
            ret, records = _read_sdr_elist(
                'ipmitool exec ' + quoted, fixed_stamp=scan_started)
        return ret, _parse_sensor_batch(records)
    except Exception:
        return 1, {}
    finally:
        if path is not None:
            try:
                os.unlink(path)
            except OSError:
                pass


def _verify_reading(snapshot, sensor_id, reading, byte, suffix):
    """Trusts one snapshot's SDR conversion only if a raw reply agrees."""
    spec = SENSOR_SPECS.get(sensor_id)
    if spec is None or sensor_id in snapshot.duplicate or reading is None:
        return False
    expected = _sensor_byte(reading, spec)
    if expected is None or expected != byte:
        return False
    with _sensor_lock:
        # A clear/write or another snapshot may have replaced it meanwhile.
        if _sensor_snapshot is not snapshot:
            return False
        _sensor_verified[sensor_id] = (spec[0], suffix)
        return True


def _verify_snapshot(snapshot):
    """Pairs the new snapshot with recent, not-yet-used raw replies."""
    with _sensor_lock:
        observations = dict(_sensor_observations)
    for sensor_id, (byte, suffix, stamp, used) in observations.items():
        if used or abs(snapshot.finished - stamp) > SENSOR_SNAPSHOT_TTL:
            continue
        reading = snapshot.readings.get(sensor_id)
        if reading is None or abs(reading.stamp - stamp) > SENSOR_SNAPSHOT_TTL:
            continue
        if _verify_reading(snapshot, sensor_id, reading, byte, suffix):
            with _sensor_lock:
                current = _sensor_observations.get(sensor_id)
                if current is not None and current[2] == stamp:
                    _sensor_observations[sensor_id] = (
                        byte, suffix, stamp, True)


def _remember_sensor_raw(sensor_id, output):
    """Records a real raw reply so SDR conversions can be verified against it."""
    parts = output.split()
    if not parts:
        return
    try:
        byte = int(parts[0], 16)
    except ValueError:
        return
    if not 0 <= byte <= 0xFF:
        return
    byte, suffix = byte, ' '.join(parts[1:])
    stamp = time.monotonic()
    with _sensor_lock:
        snapshot = _sensor_snapshot
    # A snapshot read may already have finished for this raw reply.
    verified = False
    if snapshot is not None:
        reading = snapshot.readings.get(sensor_id)
        if reading is not None and abs(reading.stamp - stamp) <= SENSOR_SNAPSHOT_TTL:
            verified = _verify_reading(
                snapshot, sensor_id, reading, byte, suffix)
    with _sensor_lock:
        _sensor_observations[sensor_id] = (byte, suffix, stamp, verified)


def _scan_once(exec_only=False):
    global _sensor_snapshot, _sensor_scan_running, _sensor_next_scan
    global _sensor_pending
    with _sensor_lock:
        generation = _sensor_generation
    scan_started = time.monotonic()
    # The normal path is one exec process. Its per-line raw bytes and status
    # words are authoritative, and at ~39 ms/transaction a 29-sensor batch
    # finishes well inside the freshness window.
    raw_ret, raw_readings = _read_sensor_batch(scan_started)
    readings = {}
    duplicate = set()
    records = []
    ret = raw_ret
    if not raw_readings and not exec_only:
        # No exec support: use the SDR fallback, which still needs a fresh
        # raw observation for every served value.
        ret, records = _read_sdr_elist(SENSOR_SNAPSHOT_CMD)
        if ret == 127:
            # No stdbuf in this container: apply the scan-start age bound.
            ret, records = _read_sdr_elist(
                SENSOR_SNAPSHOT_FALLBACK_CMD, fixed_stamp=scan_started)
        readings, duplicate = _parse_sdr_elist(records)
    finished = time.monotonic()
    snapshot = None
    if raw_readings:
        started = min(raw.stamp for raw in raw_readings.values())
        snapshot = _Snapshot({}, set(), started, finished, raw_readings)
        ret = 0
    elif not exec_only and ret == 0:
        snapshot = _Snapshot(readings, duplicate, records[0][1] if records
                             else finished, finished, {})
    else:
        ret = ret or 1
    with _sensor_lock:
        published = generation == _sensor_generation
        if published:
            _sensor_snapshot = snapshot
            # Approvals and status words belong to one fallback snapshot
            # only. The next snapshot must be proven by its own raw samples.
            _sensor_verified.clear()
            # A failed bulk read backs off for the freshness window. For a
            # successful exec batch, hold off the next refresh until its oldest
            # line expires so a single missing sensor falls back to raw instead
            # of re-running the whole batch immediately.
            if ret:
                _sensor_next_scan = finished + SENSOR_SNAPSHOT_TTL
            elif raw_readings:
                _sensor_next_scan = snapshot.started + SENSOR_SNAPSHOT_TTL
            else:
                _sensor_next_scan = 0.0
            if snapshot is not None:
                for sensor_id in list(_sensor_observations):
                    if finished - _sensor_observations[sensor_id][2] > 2 * SENSOR_SNAPSHOT_TTL:
                        del _sensor_observations[sensor_id]
        _sensor_scan_running = False
        _sensor_pending = None
    if snapshot is not None and published:
        _verify_snapshot(snapshot)


def _run_sensor_scan(exec_only=False):
    """Background entry point; an unexpected failure must not wedge scans."""
    global _sensor_scan_running, _sensor_next_scan, _sensor_pending
    try:
        _scan_once(exec_only=exec_only)
    except Exception:
        with _sensor_lock:
            _sensor_scan_running = False
            _sensor_pending = None
            _sensor_next_scan = time.monotonic() + SENSOR_SNAPSHOT_TTL


def _refresh_exec_snapshot(now):
    """Refreshes a proven exec snapshot on the first expired read of a cycle.

    Once an exec batch has succeeded in this process, the caller is already
    known to poll multiple sensors (e.g. psud or thermalctld). On the next
    poll cycle after the previous batch expires, running the exec batch
    directly on the first expired sensor (PSU 1) serves both PSU 1 and PSU 2
    from one ipmitool process instead of making PSU 1's analog reads fall back
    to individual raw forks while a background thread starts and finishes.
    """
    global _sensor_pending, _sensor_scan_running, _sensor_next_scan
    with _sensor_lock:
        if _sensor_scan_running or now < _sensor_next_scan:
            return False
        _sensor_pending = None
        _sensor_scan_running = True
        _sensor_next_scan = now + SENSOR_SNAPSHOT_TTL
        executor = _sensor_executor
    worker = lambda: _run_sensor_scan(exec_only=True)
    if executor is None:
        worker()
    else:
        executor(worker)
    return True


def _maybe_start_sensor_scan(sensor_id, now):
    """Starts the bulk read in the background; never runs it in the caller."""
    global _sensor_pending, _sensor_scan_running, _sensor_next_scan
    with _sensor_lock:
        if _sensor_scan_running or now < _sensor_next_scan:
            return
        pending = _sensor_pending
        if pending is not None and pending[0] > now:
            if pending[1] == sensor_id:
                return
        else:
            # A lone sensor read stays one raw call; only a burst pays for
            # the bulk read, which is what the daemon cycles do.
            _sensor_pending = (now + SENSOR_SCAN_TRIGGER_TTL, sensor_id)
            return
        _sensor_pending = None
        _sensor_scan_running = True
        _sensor_next_scan = now + SENSOR_SNAPSHOT_TTL
        executor = _sensor_executor
    if executor is None:
        threading.Thread(target=_run_sensor_scan, daemon=True,
                         name='seastone2-sdr-snapshot').start()
    else:
        executor(_run_sensor_scan)


def _fresh_snapshot_reply(snapshot, verified, sensor_id, now):
    """Returns a fresh reply from `snapshot` for `sensor_id`, or None.

    Also returns a boolean indicating whether the snapshot already holds a
    fresh (possibly unusable/unverified) SDR entry for this sensor, in which
    case starting another scan would not help.
    """
    spec = SENSOR_SPECS.get(sensor_id)
    if spec is None or snapshot is None:
        return None, False
    raw = (snapshot.raw_readings or {}).get(sensor_id)
    if (raw is not None and
            raw.stamp <= now < raw.stamp + SENSOR_SNAPSHOT_TTL):
        # Actual raw bytes and status from the exec batch are complete;
        # no SDR conversion or old status suffix is involved.
        return (0, _format_sensor_reply(raw.byte, raw.suffix)), True
    reading = snapshot.readings.get(sensor_id)
    fresh = (reading is not None and
             reading.stamp <= now < reading.stamp + SENSOR_SNAPSHOT_TTL)
    if sensor_id in snapshot.duplicate:
        return None, True
    if fresh and verified is not None:
        byte = _sensor_byte(reading, spec)
        scale, suffix = verified
        if byte is not None and scale == spec[0]:
            return (0, _format_sensor_reply(byte, suffix)), True
    return None, fresh


def _snapshot_reply(sensor_id, now, allow_refresh=True):
    """
    Answers one analog sensor read from the verified bulk snapshot.

    Returns (exit status, output) shaped exactly like a `raw 0x04 0x2d`
    reply, or None to let the caller run the original raw command.
    """
    if sensor_id not in SENSOR_SPECS:
        return None
    with _sensor_lock:
        snapshot = _sensor_snapshot
        verified = _sensor_verified.get(sensor_id)
    reply, handled = _fresh_snapshot_reply(snapshot, verified, sensor_id, now)
    if reply is not None:
        return reply
    if handled:
        return None
    if not allow_refresh:
        return None
    if snapshot is not None and snapshot.raw_readings:
        if _refresh_exec_snapshot(now):
            after = time.monotonic()
            with _sensor_lock:
                updated = _sensor_snapshot
                updated_verified = _sensor_verified.get(sensor_id)
            reply, _ = _fresh_snapshot_reply(
                updated, updated_verified, sensor_id, after)
            if reply is not None:
                return reply
        return None
    _maybe_start_sensor_scan(sensor_id, now)
    return None


def _cpld_reg_number(key):
    """Register number of a `raw 0x3a 0x0c 0x00 0x02 <reg>` read, or None."""
    if not key.startswith("ipmitool raw 0x3a 0x0c 0x00 0x02 "):
        return None
    parts = key.split()
    if len(parts) != 7:
        return None
    try:
        return int(parts[6], 0)
    except ValueError:
        return None


def _fan_drawer_for_presence_key(key):
    """Returns fan drawer index (0..3) for a drawer presence read, or None."""
    if not key.startswith("ipmitool raw 0x3a 0x03 0x03 "):
        return None
    parts = key.split()
    if len(parts) != 6:
        return None
    try:
        offset = int(parts[5], 0)
    except ValueError:
        return None
    return offset if 0 <= offset <= 3 else None


def _fru_id_for_presence_key(key):
    """Returns the FRU id associated with a presence/status command, or None."""
    if key == "ipmitool raw 0x04 0x2d 0x72":
        return 3
    if key == "ipmitool raw 0x04 0x2d 0x73":
        return 4
    if key.startswith("ipmitool raw 0x3a 0x03 0x03 "):
        parts = key.split()
        if len(parts) == 6:
            try:
                offset = int(parts[5], 0)
            except ValueError:
                return None
            if 0 <= offset <= 3:
                return 5 + offset
            if 4 <= offset <= 5:
                return 3 + (offset - 4)
    return None


def _observe_presence(key, result):
    # These are the fan presence command and both PSU status sensors.
    if not (key.startswith("ipmitool raw 0x3a 0x03 0x03 ") or
            key in ("ipmitool raw 0x04 0x2d 0x72",
                    "ipmitool raw 0x04 0x2d 0x73")):
        return
    previous = _presence_replies.get(key)
    if previous is not None and previous != result:
        fru_id = _fru_id_for_presence_key(key)
        suffix = ' {}'.format(fru_id) if fru_id is not None else None
        drawer = _fan_drawer_for_presence_key(key)
        dir_reg = _DRAWER_TO_FAN_DIR_REG.get(drawer)
        for cached_key in list(_cache):
            if cached_key.startswith("ipmitool fru "):
                if suffix is None or cached_key.endswith(suffix):
                    del _cache[cached_key]
            elif dir_reg is not None and _cpld_reg_number(cached_key) == dir_reg:
                del _cache[cached_key]
    _presence_replies[key] = result


def _parse_raw3a_batch(records, todo):
    """Parses marker-delimited raw 0x3a replies from one `ipmitool exec`."""
    results = {}
    current = None
    for line, stamp in records:
        text = line.strip()
        if text.startswith(RAW3A_BATCH_MARKER):
            try:
                idx = int(text[len(RAW3A_BATCH_MARKER):])
                current = todo[idx] if 0 <= idx < len(todo) else None
            except ValueError:
                current = None
            continue
        if current is None:
            continue
        parts = text.split()
        try:
            for part in parts:
                val = int(part, 16)
                if not (0 <= val <= 0xFF):
                    raise ValueError(part)
        except ValueError:
            current = None
            continue
        if parts:
            cmd_key, cmd_ttl = current
            results[cmd_key] = (cmd_ttl, ' ' + ' '.join(parts), stamp)
        current = None
    return results


def _read_raw3a_batch(todo, scan_started):
    """Runs all expired 0x3a LED/CPLD/presence reads in one `ipmitool exec`."""
    path = None
    try:
        fd, path = tempfile.mkstemp(
            prefix='seastone2-raw3a-', suffix='.txt')
        with os.fdopen(fd, 'w') as script:
            for idx, (cmd_key, _) in enumerate(todo):
                script.write('echo {}{}\n'.format(RAW3A_BATCH_MARKER, idx))
                script.write(cmd_key[len('ipmitool '):] + '\n')
        quoted = shlex.quote(path)
        ret, records = _read_sdr_elist('stdbuf -oL ipmitool exec ' + quoted)
        if ret == 127:
            ret, records = _read_sdr_elist(
                'ipmitool exec ' + quoted, fixed_stamp=scan_started)
        return ret, _parse_raw3a_batch(records, todo)
    except Exception:
        return 1, {}
    finally:
        if path is not None:
            try:
                os.unlink(path)
            except OSError:
                pass


def _raw3a_batch_reply(key, now):
    """Fallback batch for `0x3a` LED/CPLD/presence bursts without `/dev/ipmi0`.

    Single-fan or lone reads stay individual raw commands; once a daemon emits
    a burst of `_RAW3A_BURST_THRESHOLD` distinct `0x3a` reads (as thermalctld
    does), one `ipmitool exec` fetches all expired `0x3a` commands and proves
    the batch so subsequent cycles refresh on the first expired `0x3a` read.
    """
    global _raw3a_proven, _raw3a_next_scan
    if key not in _RAW3A_BATCH_KEYS:
        return None
    for k in list(_raw3a_burst):
        if _raw3a_burst[k] <= now:
            del _raw3a_burst[k]
    if now < _raw3a_next_scan:
        return None
    if not _raw3a_proven:
        _raw3a_burst[key] = now + CACHE_TTL_READ
        if len(_raw3a_burst) < _RAW3A_BURST_THRESHOLD:
            return None

    todo = [
        (cmd_key, cmd_ttl) for cmd_key, cmd_ttl in RAW3A_BATCH_CMDS
        if not (_cache.get(cmd_key) is not None and _cache[cmd_key][0] > now)
    ]
    if not todo:
        return None

    scan_started = now
    ret, parsed = _read_raw3a_batch(todo, scan_started)
    after = time.monotonic()
    if parsed:
        for cmd_key, (cmd_ttl, reply, stamp) in parsed.items():
            _observe_presence(cmd_key, (0, reply.strip()))
            _cache[cmd_key] = (stamp + cmd_ttl, (0, reply))
        _raw3a_proven = True
        _raw3a_burst.clear()
        _raw3a_next_scan = scan_started + CACHE_TTL_READ
        entry = _cache.get(key)
        if entry is not None and entry[0] > after:
            return entry[1]
        return None

    _raw3a_next_scan = after + CACHE_TTL_READ
    return None


def _cache_key_and_ttl(cmd):
    """
    Returns the cache key for a command line and how long its reply may be
    reused: 0 for a command that is not cached, None for an ipmitool command
    that is not known to be read-only.
    """
    key = ' '.join(cmd.split()).lower()
    for prefix, ttl in CACHE_TTLS:
        if key.startswith(prefix):
            if prefix == "ipmitool raw 0x3a 0x0c 0x00 0x02 ":
                reg = _cpld_reg_number(key)
                if reg == 0x62:
                    return key, 0
                if reg in _FAN_DIR_REG_TO_DRAWER:
                    return key, CACHE_TTL_STATIC
            return key, ttl
    return key, None if key.startswith('ipmitool ') else 0


# Direct /dev/ipmi0 client (#214): handles `ipmitool raw ...` and
# `ipmitool fru list|print <id>` over one persistent OpenIPMI file descriptor
# per daemon without forking `ipmitool`. Falls back to the #215 batched
# `ipmitool` path whenever `/dev/ipmi0` is unavailable.
_direct_ipmi = ipmi_dev.create_default_device()


def _run_direct_ipmi(cmd):
    device = _direct_ipmi
    if device is None:
        return None
    return ipmi_dev.run_command(device, cmd)


def run_ipmitool(cmd):
    """
    Runs an ipmitool command line through the cache, preferring direct
    `/dev/ipmi0` ioctl over forking `ipmitool`.
    Returns:
        (exit status, output) as subprocess.getstatusoutput does.
    """
    global _fru_fallback_refreshed_at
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
    if _FAN_LED_WRITE.fullmatch(key):
        # Fan LED write only changes that drawer's LED register; drop its
        # cached `0x3a 0x0b <offset>` read without invalidating unrelated
        # sensor or FRU readings.
        offset = key.split()[4]
        _cache.pop('ipmitool raw 0x3a 0x0b {}'.format(offset), None)
    elif ttl is None and not _SYSTEM_LED_WRITE.fullmatch(key):
        # A threshold/power write or an unknown ipmitool command:
        # whatever is cached may describe the state before it.
        _cache.clear()
        _drop_sensor_snapshot()
        _drop_raw3a_state()
    if not ttl:
        direct = _run_direct_ipmi(cmd)
        if direct is not None:
            return direct
        return subprocess.getstatusoutput(cmd)

    now = time.monotonic()
    sensor_id = _sensor_read_id(key)
    entry = _cache.get(key)
    if entry is not None and entry[0] > now:
        return entry[1]

    direct = _run_direct_ipmi(cmd)
    if direct is not None:
        ret, data = direct
        _observe_presence(key, (ret, data.strip()))
        if ret != 0:
            ttl = min(ttl, CACHE_TTL_READ)
        _cache[key] = (now + ttl, (ret, data))
        return ret, data

    if entry is not None and _FRU_RECORD.fullmatch(key):
        # An expired FRU record may be served once more rather than forking
        # together with the other FRUs that share its 300 s expiry.
        if now < _fru_fallback_refreshed_at + FRU_REFRESH_SPREAD:
            return entry[1]

    if sensor_id is not None:
        reply = _snapshot_reply(sensor_id, now, allow_refresh=False)
        if reply is not None:
            return reply
        reply = _snapshot_reply(sensor_id, now, allow_refresh=True)
        if reply is not None:
            return reply

    raw3a_reply = _raw3a_batch_reply(key, now)
    if raw3a_reply is not None:
        return raw3a_reply

    ret, data = subprocess.getstatusoutput(cmd)
    if ret == 0 and _FRU_RECORD.fullmatch(key):
        # Timestamp after the fork so a slow FRU read does not let the next
        # fan FRU in the same cycle fork too.
        _fru_fallback_refreshed_at = time.monotonic()
    if sensor_id is not None and ret == 0:
        # An actual raw reply is the only proof of a sensor's conversion.
        _remember_sensor_raw(sensor_id, data)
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
