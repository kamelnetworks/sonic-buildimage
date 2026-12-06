"""Direct /dev/ipmi0 OpenIPMI ioctl client and helper integration (#214).

Verifies:
  - Linux x86_64 LP64 <linux/ipmi.h> struct layouts and ioctl numbers.
  - Persistent /dev/ipmi0 handle lifecycle (O_CLOEXEC, disable async events,
    msgid correlation, skipping unsolicited events/stale msgids, EAGAIN retry,
    timeout fd reset, transport error recovery, fork safety, open backoff).
  - Exact `ipmitool raw` parsing, formatting, and non-zero completion codes.
  - Direct IPMI FRU v1.0 reading & decoding (8-bit ASCII+Latin1, 6-bit packed
    ASCII, BCD+, multi-chunk reads, checksum/format fallback, busy fallback).
  - End-to-end psud and thermalctld cycles through APIHelper, Psu, Fan,
    FanDrawer, Thermal, and Chassis with zero ipmitool subprocess forks,
    plus transparent fallback to #215's batched ipmitool path when /dev/ipmi0
    is unavailable.
"""

import ctypes
import errno
import importlib
import os
import platform
import subprocess
from unittest.mock import patch

import pytest

from test_ipmi_text import (
    FakeIpmitool,
    chassis_module,
    fan_drawer_module,
    fan_module,
    helper,
    psu_module,
    thermal_module,
)

ipmi_dev = importlib.import_module('sonic_platform.ipmi_dev')


# ------------------------------------------------------------ fake /dev/ipmi0

class FakeClock:
    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _fru_checksum(data):
    return (-sum(data)) & 0xFF


def _encode_type_len(type_code, payload):
    assert 0 <= len(payload) <= 0x3F
    return bytes(((type_code << 6) | len(payload),)) + payload


def _encode_6bit_ascii(text):
    bits = 0
    nbits = 0
    out = bytearray()
    for ch in text:
        val = ord(ch) - 0x20
        assert 0 <= val <= 0x3F
        bits |= val << nbits
        nbits += 6
        while nbits >= 8:
            out.append(bits & 0xFF)
            bits >>= 8
            nbits -= 8
    if nbits:
        out.append(bits & 0xFF)
    return bytes(out)


def _build_fru_area(prefix_bytes, encoded_fields, lang=25):
    body = bytearray(prefix_bytes)
    body[2] = lang
    for item in encoded_fields:
        body.extend(item)
    body.append(0xC1)
    # Total area length must be a multiple of 8 bytes including the checksum.
    total = ((len(body) + 1 + 7) // 8) * 8
    body[1] = total // 8
    body.extend(b'\x00' * (total - 1 - len(body)))
    body.append(_fru_checksum(body))
    return bytes(body)


def build_fru_image(board_fields=None, product_fields=None, lang=25):
    """Build a spec-compliant IPMI FRU v1.0 binary blob."""
    hdr = bytearray(8)
    hdr[0] = 0x01
    blob = bytearray(hdr)

    if board_fields is not None:
        hdr[3] = len(blob) // 8
        board = _build_fru_area(
            bytes((0x01, 0x00, lang, 0x00, 0x00, 0x00)),
            board_fields,
            lang=lang,
        )
        blob.extend(board)

    if product_fields is not None:
        hdr[4] = len(blob) // 8
        product = _build_fru_area(
            bytes((0x01, 0x00, lang)),
            product_fields,
            lang=lang,
        )
        blob.extend(product)

    hdr[7] = _fru_checksum(hdr[:7])
    blob[:8] = hdr
    return bytes(blob)


class FakeKernelIpmi:
    """In-memory stand-in for Linux's `/dev/ipmi0` `ipmi_devintf` driver."""

    def __init__(self):
        self.clock = FakeClock()
        self.pid = 4242
        self.open_errors = {}
        self.opened = []
        self.closed = []
        self.next_fd = 100
        self.open_fds = set()
        self.events_disabled_fds = set()

        # (netfn, cmd, data_bytes) -> (cc, payload_bytes)
        self.raw_handlers = {}
        # fru_id -> bytes
        self.frus = {}
        self.fru_word_access = set()
        self.fru_max_chunk = 16
        self.fru_busy_once = set()

        self.requests = []
        self._pending = {}  # fd -> list[(recv_type, msgid, bytes_with_cc)]
        self.inject_before_next_recv = []
        self.recv_eagain_once = False
        self.force_timeout_once = False
        self.force_send_errno = None

    def open(self, path, flags):
        if path in self.open_errors:
            err = self.open_errors[path]
            raise OSError(err, os.strerror(err))
        fd = self.next_fd
        self.next_fd += 1
        self.open_fds.add(fd)
        self.opened.append((path, flags))
        self._pending[fd] = []
        return fd

    def close(self, fd):
        self.closed.append(fd)
        self.open_fds.discard(fd)
        self._pending.pop(fd, None)

    def _dispatch_bmc(self, netfn, cmd, data):
        key = (netfn, cmd, data)
        if key in self.raw_handlers:
            handler = self.raw_handlers[key]
            return handler(netfn, cmd, data) if callable(handler) else handler

        if netfn == ipmi_dev.IPMI_NETFN_STORAGE and cmd == ipmi_dev.IPMI_CMD_GET_FRU_AREA_INFO:
            fru_id = data[0]
            if fru_id in self.fru_busy_once:
                self.fru_busy_once.remove(fru_id)
                return 0x81, b''
            blob = self.frus.get(fru_id)
            if blob is None:
                return 0xCB, b''
            flags = 1 if fru_id in self.fru_word_access else 0
            return 0x00, bytes((len(blob) & 0xFF, (len(blob) >> 8) & 0xFF, flags))

        if netfn == ipmi_dev.IPMI_NETFN_STORAGE and cmd == ipmi_dev.IPMI_CMD_READ_FRU_DATA:
            fru_id = data[0]
            offset = data[1] | (data[2] << 8)
            count = data[3]
            blob = self.frus.get(fru_id)
            if blob is None:
                return 0xCB, b''
            chunk = blob[offset:offset + min(count, self.fru_max_chunk)]
            return 0x00, bytes((len(chunk),)) + chunk

        return 0xC1, b''

    def ioctl(self, fd, request, arg):
        if fd not in self.open_fds:
            raise OSError(errno.EBADF, os.strerror(errno.EBADF))

        if request == ipmi_dev.IPMICTL_SET_GETS_EVENTS_CMD:
            assert isinstance(arg, ctypes.c_int)
            if arg.value == 0:
                self.events_disabled_fds.add(fd)
            return 0

        if request == ipmi_dev.IPMICTL_SEND_COMMAND:
            if self.force_send_errno is not None:
                err = self.force_send_errno
                self.force_send_errno = None
                raise OSError(err, os.strerror(err))
            assert isinstance(arg, ipmi_dev.IpmiReq)
            addr = ipmi_dev.IpmiSystemInterfaceAddr.from_address(arg.addr)
            assert addr.addr_type == ipmi_dev.IPMI_SYSTEM_INTERFACE_ADDR_TYPE
            assert addr.channel == ipmi_dev.IPMI_BMC_CHANNEL
            assert addr.lun == 0
            assert arg.addr_len == ctypes.sizeof(ipmi_dev.IpmiSystemInterfaceAddr)
            if arg.msg.data_len:
                data = ctypes.string_at(arg.msg.data, arg.msg.data_len)
            else:
                data = b''
            self.requests.append((arg.msg.netfn, arg.msg.cmd, data, arg.msgid))
            cc, payload = self._dispatch_bmc(arg.msg.netfn, arg.msg.cmd, data)
            while self.inject_before_next_recv:
                self._pending[fd].append(self.inject_before_next_recv.pop(0))
            self._pending[fd].append(
                (ipmi_dev.IPMI_RESPONSE_RECV_TYPE, arg.msgid, bytes((cc,)) + payload)
            )
            return 0

        if request == ipmi_dev.IPMICTL_RECEIVE_MSG_TRUNC:
            if self.recv_eagain_once:
                self.recv_eagain_once = False
                raise OSError(errno.EAGAIN, os.strerror(errno.EAGAIN))
            assert isinstance(arg, ipmi_dev.IpmiRecv)
            if not self._pending[fd]:
                raise OSError(errno.EAGAIN, os.strerror(errno.EAGAIN))
            recv_type, msgid, raw = self._pending[fd].pop(0)
            arg.recv_type = recv_type
            arg.msgid = msgid
            copy_len = min(len(raw), arg.msg.data_len)
            ctypes.memmove(arg.msg.data, raw, copy_len)
            arg.msg.data_len = copy_len
            return 0

        raise OSError(errno.ENOTTY, os.strerror(errno.ENOTTY))

    def select(self, rlist, wlist, xlist, timeout):
        if self.force_timeout_once:
            self.force_timeout_once = False
            self.clock.advance(timeout)
            return ([], [], [])
        ready = [fd for fd in rlist if self._pending.get(fd)]
        return (ready, [], [])

    def make_device(self, **kwargs):
        return ipmi_dev.IpmiDevice(
            open_fn=self.open,
            close_fn=self.close,
            ioctl_fn=self.ioctl,
            select_fn=self.select,
            monotonic_fn=self.clock,
            getpid_fn=lambda: self.pid,
            **kwargs,
        )


@pytest.fixture
def direct_bmc():
    kern = FakeKernelIpmi()
    dev = kern.make_device()
    fallback = FakeIpmitool()
    helper.clear_cache()
    helper._sensor_scan_running = False
    helper._sensor_next_scan = 0.0
    with patch.object(helper, '_direct_ipmi', dev), \
            patch.object(helper.time, 'monotonic', kern.clock), \
            patch.object(subprocess, 'getstatusoutput', fallback), \
            patch.object(subprocess, 'Popen', fallback.popen), \
            patch.object(helper, '_sensor_executor', lambda worker: worker()):
        yield kern, dev, fallback
    dev.close()
    helper.clear_cache()


# --------------------------------------------------------------- Linux C ABI

@pytest.mark.skipif(platform.machine() != 'x86_64', reason='x86_64 LP64 ABI check')
def test_linux_openipmi_abi_x86_64():
    """Verify ctypes struct sizes, field offsets and ioctl numbers match <linux/ipmi.h>."""
    assert ctypes.sizeof(ipmi_dev.IpmiSystemInterfaceAddr) == 8
    assert ipmi_dev.IpmiSystemInterfaceAddr.addr_type.offset == 0
    assert ipmi_dev.IpmiSystemInterfaceAddr.channel.offset == 4
    assert ipmi_dev.IpmiSystemInterfaceAddr.lun.offset == 6

    assert ctypes.sizeof(ipmi_dev.IpmiMsg) == 16
    assert ipmi_dev.IpmiMsg.netfn.offset == 0
    assert ipmi_dev.IpmiMsg.cmd.offset == 1
    assert ipmi_dev.IpmiMsg.data_len.offset == 2
    assert ipmi_dev.IpmiMsg.data.offset == 8

    assert ctypes.sizeof(ipmi_dev.IpmiReq) == 40
    assert ipmi_dev.IpmiReq.addr.offset == 0
    assert ipmi_dev.IpmiReq.addr_len.offset == 8
    assert ipmi_dev.IpmiReq.msgid.offset == 16
    assert ipmi_dev.IpmiReq.msg.offset == 24

    assert ctypes.sizeof(ipmi_dev.IpmiRecv) == 48
    assert ipmi_dev.IpmiRecv.recv_type.offset == 0
    assert ipmi_dev.IpmiRecv.addr.offset == 8
    assert ipmi_dev.IpmiRecv.addr_len.offset == 16
    assert ipmi_dev.IpmiRecv.msgid.offset == 24
    assert ipmi_dev.IpmiRecv.msg.offset == 32

    assert ipmi_dev.IPMICTL_RECEIVE_MSG_TRUNC == 0xC030690B
    assert ipmi_dev.IPMICTL_SEND_COMMAND == 0x8028690D
    assert ipmi_dev.IPMICTL_SET_GETS_EVENTS_CMD == 0x80046910


# ------------------------------------------------------- IpmiDevice lifecycle

def test_persistent_fd_reuse_and_cloexec():
    kern = FakeKernelIpmi()
    kern.raw_handlers[(0x04, 0x2D, b'\x0d')] = (0x00, b'\x1e\xc0\x00\x00')
    dev = kern.make_device()

    for _ in range(5):
        assert dev.send_raw(0x04, 0x2D, b'\x0d') == (0x00, b'\x1e\xc0\x00\x00')

    assert len(kern.opened) == 1
    path, flags = kern.opened[0]
    assert path == '/dev/ipmi0'
    assert flags & os.O_RDWR == os.O_RDWR
    if hasattr(os, 'O_CLOEXEC'):
        assert flags & os.O_CLOEXEC
    assert kern.events_disabled_fds == {100}
    dev.close()
    assert kern.closed == [100]


def test_falls_through_device_paths_and_backs_off_on_missing():
    kern = FakeKernelIpmi()
    kern.open_errors['/dev/ipmi0'] = errno.ENOENT
    kern.raw_handlers[(0x06, 0x01, b'')] = (0x00, b'\x20\x01')
    dev = kern.make_device()

    assert dev.send_raw(0x06, 0x01) == (0x00, b'\x20\x01')
    assert kern.opened[0][0] == '/dev/ipmi/0'
    dev.close()

    # Now fail all paths: backoff prevents repeated open() calls within window.
    kern2 = FakeKernelIpmi()
    for p in ipmi_dev.DEFAULT_DEVICE_PATHS:
        kern2.open_errors[p] = errno.ENOENT
    open_attempts = []
    orig_open = kern2.open

    def counting_open(path, flags):
        open_attempts.append(path)
        return orig_open(path, flags)

    kern2.open = counting_open
    dev2 = kern2.make_device()

    with pytest.raises(ipmi_dev.IpmiTransportError):
        dev2.send_raw(0x06, 0x01)
    assert len(open_attempts) == 3

    # Still within OPEN_RETRY_INTERVAL_SECS: zero new open() calls.
    kern2.clock.advance(10.0)
    with pytest.raises(ipmi_dev.IpmiTransportError):
        dev2.send_raw(0x06, 0x01)
    assert len(open_attempts) == 3

    # Once backoff expires and device appears, it recovers cleanly.
    kern2.clock.advance(ipmi_dev.OPEN_RETRY_INTERVAL_SECS)
    kern2.open_errors.clear()
    kern2.raw_handlers[(0x06, 0x01, b'')] = (0x00, b'\xaa')
    assert dev2.send_raw(0x06, 0x01) == (0x00, b'\xaa')
    assert len(open_attempts) == 4


def test_skips_unsolicited_events_stale_msgids_and_eagain():
    kern = FakeKernelIpmi()
    kern.raw_handlers[(0x04, 0x2D, b'\x72')] = (0x00, b'\x00\xc0\x01\x00')
    # Queue an async event (recv_type=2) and a stale response (msgid=999).
    kern.inject_before_next_recv = [
        (2, 0, b'\x00\xde\xad'),
        (1, 999, b'\x00\xba\xad'),
    ]
    kern.recv_eagain_once = True
    dev = kern.make_device()

    assert dev.send_raw(0x04, 0x2D, b'\x72') == (0x00, b'\x00\xc0\x01\x00')


def test_timeout_closes_fd_and_reopens_cleanly():
    kern = FakeKernelIpmi()
    kern.raw_handlers[(0x04, 0x2D, b'\x0d')] = (0x00, b'\x22\xc0\x00\x00')
    dev = kern.make_device(timeout=2.0)

    kern.force_timeout_once = True
    with pytest.raises(ipmi_dev.IpmiTransportError) as exc_info:
        dev.send_raw(0x04, 0x2D, b'\x0d')
    assert exc_info.value.errno == errno.ETIMEDOUT
    assert kern.closed == [100]

    # Next call opens a fresh fd (discarding any late reply on fd 100).
    assert dev.send_raw(0x04, 0x2D, b'\x0d') == (0x00, b'\x22\xc0\x00\x00')
    assert len(kern.opened) == 2


def test_fork_reopens_fresh_fd_in_child():
    kern = FakeKernelIpmi()
    kern.raw_handlers[(0x04, 0x2D, b'\x0d')] = (0x00, b'\x20\xc0\x00\x00')
    dev = kern.make_device()

    assert dev.send_raw(0x04, 0x2D, b'\x0d') == (0x00, b'\x20\xc0\x00\x00')
    assert len(kern.opened) == 1

    kern.pid = 9999
    assert dev.send_raw(0x04, 0x2D, b'\x0d') == (0x00, b'\x20\xc0\x00\x00')
    assert kern.closed == [100]
    assert len(kern.opened) == 2


# --------------------------------------------------------- raw & FRU parsing

def test_parse_and_format_raw_commands():
    assert ipmi_dev.parse_raw_command('ipmitool raw 0x04 0x2D 0x0d') == (0x04, 0x2D, b'\x0d')
    assert ipmi_dev.parse_raw_command('ipmitool  raw 0x3a 0x0a 4 2') == (0x3A, 0x0A, b'\x04\x02')
    assert ipmi_dev.parse_raw_command('ipmitool raw 0x06 0x01') == (0x06, 0x01, b'')
    # Shell pipelines or non-raw commands must NOT be intercepted.
    assert ipmi_dev.parse_raw_command('ipmitool raw 0x04 0x2d 0x0d | cat') is None
    assert ipmi_dev.parse_raw_command('ipmitool mc info') is None
    assert ipmi_dev.parse_raw_command('ipmitool raw 0x40 0x01') is None  # netfn > 0x3f

    assert ipmi_dev.format_raw_payload(b'') == ''
    assert ipmi_dev.format_raw_payload(b'\x00') == ' 00'
    assert ipmi_dev.format_raw_payload(b'\x1e\xc0\x00\x00') == ' 1e c0 00 00'
    # >16 bytes wraps at 16 bytes per line with leading space on each line.
    wrapped = ipmi_dev.format_raw_payload(bytes(range(18)))
    assert wrapped == (
        ' 00 01 02 03 04 05 06 07 08 09 0a 0b 0c 0d 0e 0f\n'
        ' 10 11'
    )


def test_fru_type11b_is_always_latin1_like_ipmitool():
    decode = ipmi_dev._decode_fru_field
    # Real Seastone 2 fan FRUs: the board area language is 0x13 but its
    # type 11b fields are 8-bit ASCII/Latin-1, as ipmitool's get_fru_area_str()
    # treats every 11b field. Include an even-length value ("Fan Tray 1") that
    # would also decode as valid UTF-16, to prove it stays 8-bit.
    assert decode(3, b'Celestica', 0x13) == 'Celestica'
    assert decode(3, b'Fan Tray 1', 0x13) == 'Fan Tray 1'
    assert decode(3, b'DPS-550AB-39 B', 0x13) == 'DPS-550AB-39 B'
    assert decode(3, b'R1241-F0001-01', 0x13) == 'R1241-F0001-01'

    # Latin-1 text is preserved byte-for-byte, including accents and symbols.
    assert decode(3, b'Gr\xfcn', 0x13) == 'Grün'
    assert decode(3, b'SN\xb0123', 0x13) == 'SN°123'

    # ipmitool prints 11b fields as C strings: the first NUL terminates the
    # value, rather than NULs being stripped only from the end.
    assert decode(3, b'Fan Tray 1\x00\x00', 0x13) == 'Fan Tray 1'
    assert decode(3, b'AB\x00CD', 0x13) == 'AB'

    # English language codes use the same 8-bit path.
    assert decode(3, b'Fan Tray 1', 0) == 'Fan Tray 1'
    assert decode(3, b'Fan Tray 1', 25) == 'Fan Tray 1'

    # There is no Unicode branch: UTF-16 bytes are interpreted as Latin-1 and
    # embedded NULs cut the value short exactly as above.
    czech = 'Příliš žluťoučký kůň'.encode('utf-16-le')
    cjk = '风扇'.encode('utf-16-le')
    mixed = 'Seastone 2 温度'.encode('utf-16')
    cyrillic = b'\xfe\xff' + 'Тест'.encode('utf-16-be')
    assert decode(3, czech, 0x13) == (
        czech.split(b'\x00', 1)[0].decode('latin-1')
    ) == 'P'
    assert decode(3, cjk, 0x13) == cjk.decode('latin-1')
    assert decode(3, mixed, 0x13) == (
        mixed.split(b'\x00', 1)[0].decode('latin-1')
    ) == 'ÿþS'
    assert decode(3, cyrillic, 0x13) == cyrillic.decode('latin-1')


def test_fru_type0_binary_is_lowercase_hex_like_ipmitool():
    decode = ipmi_dev._decode_fru_field
    assert decode(0, b'\x00\x0a\xff\xde', 0x13) == '000affde'
    assert decode(0, b'\xab', 0) == 'ab'
    assert decode(0, b'', 0) == ''


def test_fru_direct_decoding_ascii_6bit_bcd_and_short_chunks():
    kern = FakeKernelIpmi()
    kern.fru_max_chunk = 7  # BMC returns shorter chunks than requested
    kern.frus[5] = build_fru_image(
        board_fields=[
            _encode_type_len(3, b'Celestica'),
            _encode_type_len(3, b'Fan Tray 1'),
            _encode_type_len(2, _encode_6bit_ascii('FAN12345')),
            _encode_type_len(3, b'R1241-F0001-01'),
        ],
        product_fields=[
            _encode_type_len(3, b'Delta'),
            _encode_type_len(3, b'DPS-550AB-39 B'),
            _encode_type_len(1, bytes((0x12, 0x34))),  # BCD+ '1234'
            _encode_type_len(3, b'01'),
            _encode_type_len(3, b'SN987654'),
            _encode_type_len(0, b'\xde\xad\xbe\xef'),  # binary -> hex
        ],
    )
    dev = kern.make_device()
    ret, text = ipmi_dev.run_command(dev, 'ipmitool fru list 5')
    assert ret == 0
    assert ' Board Part Number     : R1241-F0001-01' in text
    assert ' Board Serial          : FAN12345' in text
    assert ' Product Name          : DPS-550AB-39 B' in text
    assert ' Product Part Number   : 1234' in text
    assert ' Product Serial        : SN987654' in text
    assert ' Product Asset Tag     : deadbeef' in text


def test_fru_8k_fan_area_is_read_directly_without_ipmitool(direct_bmc):
    kern, dev, fallback = direct_bmc
    image = build_fru_image(board_fields=[
        _encode_type_len(3, b'Celestica'),
        _encode_type_len(3, b'Fan Tray 1'),
        _encode_type_len(3, b'FAN-SER-8K'),
        _encode_type_len(3, b'R1241-F0001-01'),
    ])
    kern.frus[5] = image + b'\x00' * (0x2000 - len(image))

    ret, text = ipmi_dev.run_command(dev, 'ipmitool fru list 5')
    assert ret == 0
    assert ' Board Serial          : FAN-SER-8K' in text
    assert ' Board Part Number     : R1241-F0001-01' in text
    assert fallback.calls == []
    # Only the declared header/board areas are read, not all 8192 bytes.
    fru_reads = [r for r in kern.requests if r[:2] == (0x0A, 0x11)]
    assert 0 < len(fru_reads) < 32


def test_fru_language_0x13_fan_fields_are_direct_latin1(direct_bmc):
    kern, dev, fallback = direct_bmc
    image = build_fru_image(
        board_fields=[
            _encode_type_len(3, b'Celestica'),
            _encode_type_len(3, b'Fan Tray 1'),
            _encode_type_len(3, b'SG-FAN-0005'),
            _encode_type_len(3, b'R1241-F0001-01'),
        ],
        product_fields=[
            _encode_type_len(3, b'Delta'),
            _encode_type_len(3, b'DPS-550AB-39 B'),
            _encode_type_len(3, b'PN1'),
            _encode_type_len(3, b'01'),
            _encode_type_len(3, b'FAN-SER-0005'),
        ],
        lang=0x13,
    )
    kern.frus[5] = image + b'\x00' * (0x2000 - len(image))

    ret, text = ipmi_dev.run_command(dev, 'ipmitool fru list 5')
    assert ret == 0
    assert ' Board Mfg             : Celestica' in text
    assert ' Board Product         : Fan Tray 1' in text
    assert ' Board Serial          : SG-FAN-0005' in text
    assert ' Board Part Number     : R1241-F0001-01' in text
    assert ' Product Manufacturer  : Delta' in text
    assert ' Product Name          : DPS-550AB-39 B' in text
    assert ' Product Serial        : FAN-SER-0005' in text

    # The consumer path uses the same direct record and must not fork.
    assert helper.APIHelper().ipmi_fru_id(5, 'Board Serial') == (
        True, ' Board Serial          : SG-FAN-0005'
    )
    fan = fan_module.Fan(0, 0)
    assert fan.get_model() == 'R1241-F0001-01'
    assert fan.get_serial() == 'SG-FAN-0005'
    assert fallback.calls == []


def test_fru_absent_returns_error_without_fallback(direct_bmc):
    kern, dev, fallback = direct_bmc
    # FRU 3 absent -> BMC answers 0xCB -> no ipmitool subprocess fallback.
    ret, _ = helper.run_ipmitool('ipmitool fru print 3')
    assert ret != 0
    assert fallback.calls == []


def test_fru_bad_checksum_or_busy_falls_back_to_ipmitool(direct_bmc):
    kern, dev, fallback = direct_bmc
    bad_blob = bytearray(build_fru_image(product_fields=[_encode_type_len(3, b'X')]))
    bad_blob[7] ^= 0xFF  # corrupt header checksum
    kern.frus[3] = bytes(bad_blob)
    fallback.responses['ipmitool fru print 3'] = ' Product Name          : FALLBACK-PSU'

    assert helper.APIHelper().ipmi_fru_id(3, 'Product Name') == (
        True, ' Product Name          : FALLBACK-PSU'
    )
    assert fallback.calls == ['ipmitool fru print 3']

    # Transient 0x81 FRU-busy also falls back cleanly.
    helper.clear_cache()
    fallback.calls.clear()
    kern.frus[4] = build_fru_image(product_fields=[
        _encode_type_len(3, b'Delta'),
        _encode_type_len(3, b'DPS-550AB-39 B'),
    ])
    kern.fru_busy_once.add(4)
    fallback.responses['ipmitool fru print 4'] = ' Product Name          : BUSY-FALLBACK'
    assert helper.APIHelper().ipmi_fru_id(4, 'Product Name') == (
        True, ' Product Name          : BUSY-FALLBACK'
    )
    assert fallback.calls == ['ipmitool fru print 4']


def test_nonzero_raw_cc_does_not_fork_ipmitool(direct_bmc):
    kern, dev, fallback = direct_bmc
    kern.raw_handlers[(0x04, 0x2D, b'\x0d')] = (0xCB, b'')
    status, out = helper.APIHelper().ipmi_raw('0x04', '0x2D 0x0d')
    assert status is False
    assert out == ''
    assert fallback.calls == []


# ----------------------------------------- end-to-end zero-fork daemon cycles

def _populate_full_seastone2_bmc(kern):
    # PSU 1 & PSU 2 analog sensors + discrete status.
    for sid, val in (
        (0x0D, 30), (0x0E, 35), (0x0F, 120), (0x10, 10), (0x11, 12),
        (0x17, 32), (0x18, 37), (0x19, 121), (0x1A, 11), (0x1B, 13),
    ):
        kern.raw_handlers[(0x04, 0x2D, bytes((sid,)))] = (0x00, bytes((val, 0xC0, 0x00, 0x00)))
    kern.raw_handlers[(0x04, 0x2D, b'\x72')] = (0x00, b'\x00\xc0\x01\x00')
    kern.raw_handlers[(0x04, 0x2D, b'\x73')] = (0x00, b'\x00\xc0\x01\x00')

    # Board/ASIC/CPU thermals + thresholds.
    for sid in (0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x4C, 0x56):
        kern.raw_handlers[(0x04, 0x2D, bytes((sid,)))] = (0x00, b'\x28\xc0\x00\x00')
    for sid in (0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x4C, 0x56, 0x0D, 0x0E, 0x17, 0x18):
        kern.raw_handlers[(0x04, 0x27, bytes((sid,)))] = (
            0x00, b'\x1b\x00\x00\x00\x4b\x55\x00'
        )

    # 8 chassis fans (0x80..0x87) + 2 PSU fans (0x8a, 0x8b).
    for sid in list(range(0x80, 0x88)) + [0x8A, 0x8B]:
        kern.raw_handlers[(0x04, 0x2D, bytes((sid,)))] = (0x00, b'\x40\xc0\x00\x00')

    # Fan & PSU presence (0x3a 0x03 0x03 0..5).
    for idx in range(6):
        kern.raw_handlers[(0x3A, 0x03, bytes((0x03, idx)))] = (0x00, b'\x00')

    # Fan direction & CPLD PWM registers (0x3a 0x0c 0x00 0x02 <reg>).
    for reg in (0x40, 0x41, 0x44, 0x45, 0x4C, 0x4D, 0x50, 0x51):
        val = 0x08 if reg in (0x41, 0x45, 0x4D, 0x51) else 0x80
        kern.raw_handlers[(0x3A, 0x0C, bytes((0x00, 0x02, reg)))] = (0x00, bytes((val,)))

    # Fan LEDs (read 0x3a 0x0b 4..7, write 0x3a 0x0a 4..7 0..2) & system LED.
    for idx in range(4, 8):
        kern.raw_handlers[(0x3A, 0x0B, bytes((idx,)))] = (0x00, b'\x02')
        for color in range(3):
            kern.raw_handlers[(0x3A, 0x0A, bytes((idx, color)))] = (0x00, b'')
    kern.raw_handlers[(0x3A, 0x0C, b'\x00\x02\x62')] = (0x00, b'\x10')
    kern.raw_handlers[(0x3A, 0x0C, b'\x00\x03\x62\x10')] = (0x00, b'')

    # PSU FRUs 3 & 4 and Fan FRUs 5..8.
    kern.frus[3] = build_fru_image(product_fields=[
        _encode_type_len(3, b'Delta'),
        _encode_type_len(3, b'DPS-550AB-39 B'),
        _encode_type_len(3, b'PN1'),
        _encode_type_len(3, b'01'),
        _encode_type_len(3, b'PSU1-SER-001'),
    ])
    kern.frus[4] = build_fru_image(product_fields=[
        _encode_type_len(3, b'Delta'),
        _encode_type_len(3, b'DPS-550AB-39 A'),
        _encode_type_len(3, b'PN2'),
        _encode_type_len(3, b'01'),
        _encode_type_len(3, b'PSU2-SER-002'),
    ])
    for fru_id in range(5, 9):
        # Seastone 2 fan FRUs report an 8 KiB area even though only the first
        # few hundred bytes are used; the direct reader must not fall back.
        # The lab FRUs declare language 0x13 but carry 8-bit ASCII fields.
        image = build_fru_image(board_fields=[
            _encode_type_len(3, b'Celestica'),
            _encode_type_len(3, b'Fan Tray 1'),
            _encode_type_len(3, 'FAN-SER-{}'.format(fru_id).encode()),
            _encode_type_len(3, b'R1241-F0001-01'),
        ], lang=0x13)
        kern.frus[fru_id] = image + b'\x00' * (0x2000 - len(image))


def test_psud_steady_state_zero_ipmitool_forks_and_fru_swap(direct_bmc):
    kern, dev, fallback = direct_bmc
    _populate_full_seastone2_bmc(kern)

    psus = [psu_module.Psu(0), psu_module.Psu(1)]
    for cycle in range(5):
        if cycle > 0:
            kern.clock.advance(3.5)
        assert psus[0].get_presence() is True
        assert psus[0].get_status() is True
        assert psus[0].get_temperature() == 30.0
        assert psus[0].get_voltage() == 12.0
        assert psus[0].get_current() == 3.0
        assert psus[0].get_power() == 60.0
        assert psus[0].get_model() == 'DPS-550AB-39 B'
        assert psus[0].get_serial() == 'PSU1-SER-001'
        assert psus[1].get_presence() is True
        assert psus[1].get_voltage() == 12.1
        assert psus[1].get_model() == 'DPS-550AB-39 A'
        assert psus[1].get_serial() == 'PSU2-SER-002'

    # Zero ipmitool subprocesses across all 5 cycles; single /dev/ipmi0 open.
    assert fallback.calls == []
    assert len(kern.opened) == 1

    # PSU 1 swap invalidates only FRU 3, still zero ipmitool forks.
    kern.clock.advance(3.5)
    kern.raw_handlers[(0x04, 0x2D, b'\x72')] = (0x00, b'\x00\xc0\x00\x00')
    assert psus[0].get_presence() is False
    assert psus[0].get_model() == 'N/A'

    kern.clock.advance(3.5)
    kern.raw_handlers[(0x04, 0x2D, b'\x72')] = (0x00, b'\x00\xc0\x01\x00')
    kern.frus[3] = build_fru_image(product_fields=[
        _encode_type_len(3, b'Delta'),
        _encode_type_len(3, b'DPS-550AB-39 B'),
        _encode_type_len(3, b'PN1'),
        _encode_type_len(3, b'01'),
        _encode_type_len(3, b'PSU1-SER-NEW'),
    ])
    assert psus[0].get_presence() is True
    assert psus[0].get_serial() == 'PSU1-SER-NEW'
    assert fallback.calls == []


def test_thermalctld_cycles_including_fru_refresh_zero_ipmitool_forks(direct_bmc):
    kern, dev, fallback = direct_bmc
    _populate_full_seastone2_bmc(kern)

    thermals = [thermal_module.Thermal(i) for i in range(13)]
    chassis_fans = [
        fan_module.Fan(tray, idx)
        for tray in range(4) for idx in range(2)
    ]
    psu_fans = [
        fan_module.Fan(0, 0, is_psu_fan=True, psu_index=i) for i in range(2)
    ]
    drawers = [
        fan_drawer_module.FanDrawer(tray, chassis_fans[tray * 2:(tray + 1) * 2])
        for tray in range(4)
    ]
    chassis = object.__new__(chassis_module.Chassis)
    chassis._api_helper = helper.APIHelper()

    # Run cycles across the 300 s static TTL boundary so FRU refresh also runs.
    steady_cycle_requests = None
    for step in (0, 60, 120, 305):
        if step:
            kern.clock.advance(step)
        req_start = len(kern.requests)
        for t in thermals:
            assert t.get_temperature() > 0
            assert t.get_high_threshold() == 75.0
            assert t.get_high_critical_threshold() == 85.0
        for f in chassis_fans:
            assert f.get_presence() is True
            assert f.get_speed() > 0
            assert f.get_target_speed() == 50
            assert f.get_direction() == f.FAN_DIRECTION_INTAKE
            assert f.get_model() == 'R1241-F0001-01'
            assert f.get_serial().startswith('FAN-SER-')
            assert f.get_status_led() == f.STATUS_LED_COLOR_GREEN
        assert psu_fans[0].get_direction() == psu_fans[0].FAN_DIRECTION_INTAKE
        assert psu_fans[1].get_direction() == psu_fans[1].FAN_DIRECTION_EXHAUST
        for d in drawers:
            assert d.set_status_led(d.STATUS_LED_COLOR_GREEN) is True
        assert chassis.get_status_led() == 'green'
        assert chassis.set_status_led('green') is True
        if step == 60:
            steady_cycle_requests = kern.requests[req_start:]

    # Zero ipmitool forks across all 4 thermalctld cycles (including the 8 KiB
    # fan FRU refresh at the static TTL boundary).
    assert fallback.calls == []
    assert len(kern.opened) == 1
    # On steady-state cycle 2 (60 s):
    # - 8 fan LED reads deduplicate to 4 (one per drawer),
    # - 4 fan direction CPLD reads stay cached (0 ioctls),
    # - 6 FRU records stay cached (0 FRU ioctls).
    fan_led_reads = [r for r in steady_cycle_requests if r[:2] == (0x3A, 0x0B)]
    dir_reads = [
        r for r in steady_cycle_requests
        if r[:2] == (0x3A, 0x0C) and len(r[2]) == 3 and r[2][1] == 0x02
        and r[2][2] in (0x41, 0x45, 0x4D, 0x51)
    ]
    fru_reads = [r for r in steady_cycle_requests if r[:2] in ((0x0A, 0x10), (0x0A, 0x11))]
    assert len(fan_led_reads) == 4
    assert dir_reads == []
    assert fru_reads == []


def test_unavailable_dev_ipmi_falls_back_to_ipmitool_transparently():
    kern = FakeKernelIpmi()
    for p in ipmi_dev.DEFAULT_DEVICE_PATHS:
        kern.open_errors[p] = errno.EACCES
    dev = kern.make_device()
    fallback = FakeIpmitool()
    fallback.responses['ipmitool raw 0x04 0x2D 0x0d'] = ' 21 c0 00 00'
    fallback.responses['ipmitool raw 0x3a 0x0b 4'] = ' 02'

    helper.clear_cache()
    helper._sensor_scan_running = False
    helper._sensor_next_scan = 0.0
    with patch.object(helper, '_direct_ipmi', dev), \
            patch.object(helper.time, 'monotonic', kern.clock), \
            patch.object(subprocess, 'getstatusoutput', fallback), \
            patch.object(subprocess, 'Popen', fallback.popen), \
            patch.object(helper, '_sensor_executor', lambda worker: worker()):
        assert psu_module.Psu(0).get_temperature() == 33.0
        assert fan_module.Fan(0, 0).get_status_led() == 'green'
    assert 'ipmitool raw 0x04 0x2D 0x0d' in fallback.calls
    assert 'ipmitool raw 0x3a 0x0b 4' in fallback.calls
    helper.clear_cache()
