#!/usr/bin/env python

"""Direct Linux OpenIPMI (/dev/ipmi0) client for Seastone 2 (#214).

The pmon container has no python-ipmi or pyghmi wheel, and forking `ipmitool`
costs ~0.17 s of CPU per process on Seastone 2 (startup + KCS open). Talking
to the kernel `ipmi_devintf` character device directly via ioctl keeps one
persistent file descriptor per daemon and avoids subprocess forks for every
`ipmitool raw` and `ipmitool fru list|print` transaction, while preserving
exact `ipmitool` textual output semantics for callers in psu.py, fan.py,
thermal.py and chassis.py.

When `/dev/ipmi0` is unavailable (e.g. unprivileged host CLI, missing device
node, or an unsupported FRU encoding), `run_command()` returns `None` so
`helper.run_ipmitool()` transparently falls back to the `ipmitool` path.
"""

import atexit
import ctypes
import errno
import fcntl
import os
import re
import select
import threading
import time

# ------------------------------------------------------------------ Linux ABI
# Exact constants and structures from <linux/ipmi.h> and <asm-generic/ioctl.h>.

_IOC_NONE = 0
_IOC_WRITE = 1
_IOC_READ = 2

_IOC_NRBITS = 8
_IOC_TYPEBITS = 8
_IOC_SIZEBITS = 14

_IOC_NRSHIFT = 0
_IOC_TYPESHIFT = _IOC_NRSHIFT + _IOC_NRBITS
_IOC_SIZESHIFT = _IOC_TYPESHIFT + _IOC_TYPEBITS
_IOC_DIRSHIFT = _IOC_SIZESHIFT + _IOC_SIZEBITS


def _ioc(direction, ioc_type, nr, size):
    return (
        (direction << _IOC_DIRSHIFT)
        | (ord(ioc_type) << _IOC_TYPESHIFT)
        | (nr << _IOC_NRSHIFT)
        | (size << _IOC_SIZESHIFT)
    )


def _ior(ioc_type, nr, size):
    return _ioc(_IOC_READ, ioc_type, nr, size)


def _iowr(ioc_type, nr, size):
    return _ioc(_IOC_READ | _IOC_WRITE, ioc_type, nr, size)


IPMI_SYSTEM_INTERFACE_ADDR_TYPE = 0x0C
IPMI_BMC_CHANNEL = 0x0F
IPMI_RESPONSE_RECV_TYPE = 1
IPMI_MAX_ADDR_SIZE = 32
IPMI_MAX_MSG_LENGTH = 272


class IpmiSystemInterfaceAddr(ctypes.Structure):
    _fields_ = [
        ('addr_type', ctypes.c_int),
        ('channel', ctypes.c_short),
        ('lun', ctypes.c_ubyte),
    ]


class IpmiMsg(ctypes.Structure):
    _fields_ = [
        ('netfn', ctypes.c_ubyte),
        ('cmd', ctypes.c_ubyte),
        ('data_len', ctypes.c_ushort),
        ('data', ctypes.c_void_p),
    ]


class IpmiReq(ctypes.Structure):
    _fields_ = [
        ('addr', ctypes.c_void_p),
        ('addr_len', ctypes.c_uint),
        ('msgid', ctypes.c_long),
        ('msg', IpmiMsg),
    ]


class IpmiRecv(ctypes.Structure):
    _fields_ = [
        ('recv_type', ctypes.c_int),
        ('addr', ctypes.c_void_p),
        ('addr_len', ctypes.c_uint),
        ('msgid', ctypes.c_long),
        ('msg', IpmiMsg),
    ]


IPMICTL_RECEIVE_MSG_TRUNC = _iowr('i', 11, ctypes.sizeof(IpmiRecv))
IPMICTL_SEND_COMMAND = _ior('i', 13, ctypes.sizeof(IpmiReq))
IPMICTL_SET_GETS_EVENTS_CMD = _ior('i', 16, ctypes.sizeof(ctypes.c_int))

DEFAULT_DEVICE_PATHS = ('/dev/ipmi0', '/dev/ipmi/0', '/dev/ipmidev/0')
DEFAULT_TIMEOUT_SECS = 5.0
OPEN_RETRY_INTERVAL_SECS = 30.0

# IPMI Storage commands for FRU inventory.
IPMI_NETFN_STORAGE = 0x0A
IPMI_CMD_GET_FRU_AREA_INFO = 0x10
IPMI_CMD_READ_FRU_DATA = 0x11
FRU_READ_CHUNK_SIZE = 16
# Seastone 2 fan FRUs (ids 5-8) report an 8 KiB inventory area (0x2000) even
# though only the header and board/product areas are populated. Reading those
# declared areas directly costs a handful of ioctls; `ipmitool fru list` reads
# the whole device and was the remaining fork/CPU peak (#214).
FRU_MAX_AREA_SIZE = 0x2000

_RAW_CMD = re.compile(
    r'^\s*ipmitool\s+raw\s+((?:(?:0x[0-9a-f]+|[0-9]+)\s+)+(?:0x[0-9a-f]+|[0-9]+))\s*$',
    re.IGNORECASE,
)
_FRU_CMD = re.compile(
    r'^\s*ipmitool\s+fru\s+(?:list|print)\s+([0-9]+)\s*$',
    re.IGNORECASE,
)

_BOARD_FIELDS = (
    'Board Mfg',
    'Board Product',
    'Board Serial',
    'Board Part Number',
    'Board FRU ID',
)
_PRODUCT_FIELDS = (
    'Product Manufacturer',
    'Product Name',
    'Product Part Number',
    'Product Version',
    'Product Serial',
    'Product Asset Tag',
    'Product FRU ID',
)
_BCD_PLUS = '0123456789 -.'


class IpmiTransportError(OSError):
    """Kernel /dev/ipmi0 transport failure (unavailable, I/O error, timeout)."""


class IpmiDevice:
    """Thread-safe, lazy persistent handle to Linux's `/dev/ipmi0`."""

    def __init__(
        self,
        device_paths=DEFAULT_DEVICE_PATHS,
        timeout=DEFAULT_TIMEOUT_SECS,
        open_retry_interval=OPEN_RETRY_INTERVAL_SECS,
        open_fn=os.open,
        close_fn=os.close,
        ioctl_fn=fcntl.ioctl,
        select_fn=select.select,
        monotonic_fn=time.monotonic,
        getpid_fn=os.getpid,
    ):
        self._device_paths = tuple(device_paths)
        self._timeout = float(timeout)
        self._open_retry_interval = float(open_retry_interval)
        self._open = open_fn
        self._close = close_fn
        self._ioctl = ioctl_fn
        self._select = select_fn
        self._monotonic = monotonic_fn
        self._getpid = getpid_fn

        self._lock = threading.Lock()
        self._fd = None
        self._pid = None
        self._msgid = 0
        self._open_retry_after = 0.0

    def _close_locked(self):
        fd = self._fd
        self._fd = None
        self._pid = None
        if fd is not None:
            try:
                self._close(fd)
            except OSError:
                pass

    def close(self):
        with self._lock:
            self._close_locked()

    def reset(self):
        with self._lock:
            self._close_locked()
            self._open_retry_after = 0.0

    def _ensure_open_locked(self, now):
        pid = self._getpid()
        if self._fd is not None:
            if self._pid == pid:
                return self._fd
            # Re-open in a forked child so parent and child have independent
            # kernel IPMI user handles and msgid namespaces.
            self._close_locked()

        if now < self._open_retry_after:
            raise IpmiTransportError(
                errno.ENOENT, 'IPMI device unavailable (backoff active)'
            )

        flags = os.O_RDWR | getattr(os, 'O_CLOEXEC', 0)
        last_err = None
        for path in self._device_paths:
            try:
                fd = self._open(path, flags)
            except OSError as exc:
                last_err = exc
                continue
            try:
                disable_events = ctypes.c_int(0)
                self._ioctl(fd, IPMICTL_SET_GETS_EVENTS_CMD, disable_events)
            except OSError as exc:
                if exc.errno not in (errno.ENOTTY, errno.EINVAL):
                    try:
                        self._close(fd)
                    except OSError:
                        pass
                    last_err = exc
                    continue
            self._fd = fd
            self._pid = pid
            self._open_retry_after = 0.0
            return fd

        self._open_retry_after = now + self._open_retry_interval
        if last_err is not None:
            raise IpmiTransportError(last_err.errno, last_err.strerror) from last_err
        raise IpmiTransportError(errno.ENOENT, 'no IPMI device paths configured')

    def send_raw(self, netfn, cmd, data=b'', timeout=None):
        """Send one IPMI request to the BMC system interface.

        Returns:
            (completion_code: int, payload: bytes)
        Raises:
            IpmiTransportError on device open, ioctl, or timeout failure.
        """
        if not (0 <= netfn <= 0x3F):
            raise ValueError('netfn out of range: {}'.format(netfn))
        if not (0 <= cmd <= 0xFF):
            raise ValueError('cmd out of range: {}'.format(cmd))
        data_bytes = bytes(data)
        if len(data_bytes) > IPMI_MAX_MSG_LENGTH:
            raise ValueError('request data too long: {}'.format(len(data_bytes)))

        wait_secs = self._timeout if timeout is None else float(timeout)

        with self._lock:
            now = self._monotonic()
            fd = self._ensure_open_locked(now)

            self._msgid = (self._msgid % 0x7FFFFFFF) + 1
            msgid = self._msgid

            sys_addr = IpmiSystemInterfaceAddr(
                addr_type=IPMI_SYSTEM_INTERFACE_ADDR_TYPE,
                channel=IPMI_BMC_CHANNEL,
                lun=0,
            )
            if data_bytes:
                req_buf = (ctypes.c_ubyte * len(data_bytes))(*data_bytes)
                req_data_ptr = ctypes.addressof(req_buf)
            else:
                req_buf = None
                req_data_ptr = 0

            req = IpmiReq(
                addr=ctypes.addressof(sys_addr),
                addr_len=ctypes.sizeof(sys_addr),
                msgid=msgid,
                msg=IpmiMsg(
                    netfn=netfn,
                    cmd=cmd,
                    data_len=len(data_bytes),
                    data=req_data_ptr,
                ),
            )
            try:
                self._ioctl(fd, IPMICTL_SEND_COMMAND, req)
            except OSError as exc:
                self._close_locked()
                raise IpmiTransportError(exc.errno, exc.strerror) from exc

            # Keep references to request buffers alive through the send ioctl.
            del req_buf, sys_addr

            deadline = self._monotonic() + wait_secs
            while True:
                remaining = deadline - self._monotonic()
                if remaining <= 0:
                    self._close_locked()
                    raise IpmiTransportError(
                        errno.ETIMEDOUT, 'timed out waiting for IPMI response'
                    )
                try:
                    readable, _, _ = self._select([fd], [], [], remaining)
                except OSError as exc:
                    if exc.errno == errno.EINTR:
                        continue
                    self._close_locked()
                    raise IpmiTransportError(exc.errno, exc.strerror) from exc

                if not readable:
                    self._close_locked()
                    raise IpmiTransportError(
                        errno.ETIMEDOUT, 'timed out waiting for IPMI response'
                    )

                recv_addr = (ctypes.c_ubyte * IPMI_MAX_ADDR_SIZE)()
                recv_data = (ctypes.c_ubyte * IPMI_MAX_MSG_LENGTH)()
                recv = IpmiRecv(
                    recv_type=0,
                    addr=ctypes.addressof(recv_addr),
                    addr_len=IPMI_MAX_ADDR_SIZE,
                    msgid=0,
                    msg=IpmiMsg(
                        netfn=0,
                        cmd=0,
                        data_len=IPMI_MAX_MSG_LENGTH,
                        data=ctypes.addressof(recv_data),
                    ),
                )
                try:
                    self._ioctl(fd, IPMICTL_RECEIVE_MSG_TRUNC, recv)
                except OSError as exc:
                    if exc.errno == errno.EAGAIN:
                        continue
                    self._close_locked()
                    raise IpmiTransportError(exc.errno, exc.strerror) from exc

                if (
                    recv.recv_type != IPMI_RESPONSE_RECV_TYPE
                    or recv.msgid != msgid
                ):
                    continue

                data_len = recv.msg.data_len
                if data_len < 1 or data_len > IPMI_MAX_MSG_LENGTH:
                    self._close_locked()
                    raise IpmiTransportError(
                        errno.EIO, 'invalid IPMI response length: {}'.format(data_len)
                    )
                cc = int(recv_data[0])
                payload = bytes(recv_data[1:data_len])
                return cc, payload


# --------------------------------------------------------- raw command bridge

def parse_raw_command(cmd):
    """Parse `ipmitool raw <netfn> <cmd> [bytes...]` or return None."""
    match = _RAW_CMD.fullmatch(cmd)
    if not match:
        return None
    tokens = match.group(1).split()
    if len(tokens) < 2:
        return None
    try:
        values = [int(tok, 0) for tok in tokens]
    except ValueError:
        return None
    netfn, ipmi_cmd = values[0], values[1]
    data = values[2:]
    if not (0 <= netfn <= 0x3F and 0 <= ipmi_cmd <= 0xFF):
        return None
    if any(not (0 <= b <= 0xFF) for b in data):
        return None
    return netfn, ipmi_cmd, bytes(data)


def format_raw_payload(payload):
    """Format raw IPMI response bytes identically to `ipmitool raw`."""
    if not payload:
        return ''
    lines = []
    for offset in range(0, len(payload), 16):
        chunk = payload[offset:offset + 16]
        lines.append(' ' + ' '.join('{:02x}'.format(b) for b in chunk))
    return '\n'.join(lines)


# -------------------------------------------------------- FRU command bridge

def parse_fru_command(cmd):
    """Parse `ipmitool fru (list|print) <id>` or return None."""
    match = _FRU_CMD.fullmatch(cmd)
    if not match:
        return None
    fru_id = int(match.group(1), 10)
    if not (0 <= fru_id <= 254):
        return None
    return fru_id


def _decode_6bit_ascii(raw):
    chars = []
    bits = 0
    nbits = 0
    for byte in raw:
        bits |= byte << nbits
        nbits += 8
        while nbits >= 6:
            chars.append(chr((bits & 0x3F) + 0x20))
            bits >>= 6
            nbits -= 6
    return ''.join(chars)


def _decode_bcd_plus(raw):
    chars = []
    for byte in raw:
        for nibble in ((byte >> 4) & 0x0F, byte & 0x0F):
            if nibble >= len(_BCD_PLUS):
                return None
            chars.append(_BCD_PLUS[nibble])
    return ''.join(chars)


def _decode_utf16_fru(raw):
    """Decode a plausible 2-byte Unicode FRU field, or return None.

    IPMI FRU v1.0 defines type 11b fields as 16-bit Unicode for non-English
    language codes, but vendors also put 8-bit Latin-1 text behind a
    non-English code (Seastone 2 fan FRUs 5-8 use language 0x13). Only accept
    a Unicode decode when the bytes are even-length, decode cleanly and yield
    printable characters; otherwise let the caller use ipmitool's 8-bit path.
    """
    if len(raw) < 2 or len(raw) % 2:
        return None

    # Printable single-byte text (including NUL padding) is the vendor-wrapped
    # 8-bit form ipmitool prints. This also catches even-length values such as
    # "Fan Tray 1", which would otherwise decode to printable CJK as UTF-16.
    text8 = raw.rstrip(b'\x00')
    if text8 and all(0x20 <= byte <= 0x7E for byte in text8):
        return None

    data = raw
    while len(data) >= 2 and data[-2:] == b'\x00\x00':
        data = data[:-2]
    if not data:
        return ''

    if data.startswith(b'\xff\xfe'):
        encoding = 'utf-16-le'
        data = data[2:]
    elif data.startswith(b'\xfe\xff'):
        encoding = 'utf-16-be'
        data = data[2:]
    else:
        # No BOM: prefer the little-endian convention, but use NUL placement
        # to recognise big-endian text whose ASCII bytes sit at odd offsets.
        even_nuls = data[0::2].count(0)
        odd_nuls = data[1::2].count(0)
        encoding = 'utf-16-be' if even_nuls > odd_nuls else 'utf-16-le'

    try:
        text = data.decode(encoding)
    except UnicodeDecodeError:
        return None
    if not text:
        return ''
    # Trailing NUL code units were stripped above; any remaining control or
    # unassigned character means this is not genuine printable Unicode.
    if not all(char.isprintable() for char in text):
        return None
    return text


def _decode_fru_field(type_code, raw, lang):
    if not raw:
        return ''
    if type_code == 3:
        # ipmitool's lib/ipmi_fru.c:get_fru_area_str() has no Unicode branch:
        # its 11b case memcpy()s the field bytes and prints them as 8-bit
        # characters regardless of the area language code. Mirror that for
        # English (0/25) and for bytes that are not genuine 2-byte Unicode;
        # only use UTF-16 for a valid, printable non-English field.
        if lang not in (0, 25):
            value = _decode_utf16_fru(raw)
            if value is not None:
                return value
        return raw.decode('latin-1').rstrip('\x00')
    if type_code == 2:
        return _decode_6bit_ascii(raw).rstrip('\x00')
    if type_code == 1:
        return _decode_bcd_plus(raw)
    # Type 0 (binary/unspecified) with non-empty data: fall back to ipmitool.
    return None


def _parse_fru_area(area, start_offset, field_names):
    """Parse a Board or Product FRU info area into (label, value) pairs.

    Returns None if the area fails format/checksum validation so the caller can
    fall back to `ipmitool fru`.
    """
    if len(area) < 8 or (area[0] & 0x0F) != 1:
        return None
    area_len = area[1] * 8
    if area_len < 8 or area_len > len(area):
        return None
    if (sum(area[:area_len]) & 0xFF) != 0:
        return None
    lang = area[2]
    pos = start_offset
    limit = area_len - 1  # last byte is the area checksum
    fields = []
    idx = 0
    while pos < limit:
        tl = area[pos]
        pos += 1
        if tl == 0xC1:
            break
        type_code = (tl >> 6) & 0x03
        length = tl & 0x3F
        if pos + length > limit:
            return None
        raw = area[pos:pos + length]
        pos += length
        if idx < len(field_names):
            value = _decode_fru_field(type_code, raw, lang)
            if value is None:
                return None
            if value:
                fields.append((field_names[idx], value))
        idx += 1
    return fields


def _read_fru_bytes(device, fru_id, offset, length):
    """Read `length` bytes from FRU `fru_id` starting at `offset`."""
    buf = bytearray()
    pos = offset
    end = offset + length
    while pos < end:
        chunk = min(FRU_READ_CHUNK_SIZE, end - pos)
        req = bytes((fru_id, pos & 0xFF, (pos >> 8) & 0xFF, chunk))
        cc, payload = device.send_raw(
            IPMI_NETFN_STORAGE, IPMI_CMD_READ_FRU_DATA, req
        )
        if cc != 0:
            return cc, None
        if not payload:
            return None, None
        count = payload[0]
        data = payload[1:1 + count]
        if count == 0 or len(data) < count:
            return None, None
        buf.extend(data[:end - pos])
        pos += len(data)
    return 0, bytes(buf[:length])


def _read_fru_area(device, fru_id, offset, area_size):
    if offset == 0 or offset + 8 > area_size:
        return 0, None
    cc, prefix = _read_fru_bytes(device, fru_id, offset, 8)
    if cc != 0 or prefix is None:
        return cc, None
    if (prefix[0] & 0x0F) != 1:
        return None, None
    area_len = prefix[1] * 8
    if area_len < 8 or offset + area_len > area_size:
        return None, None
    if area_len == 8:
        return 0, prefix
    cc, rest = _read_fru_bytes(device, fru_id, offset + 8, area_len - 8)
    if cc != 0 or rest is None:
        return cc, None
    return 0, prefix + rest


def read_fru_text(device, fru_id):
    """Read FRU `fru_id` over `/dev/ipmi0` and format like `ipmitool fru print`.

    Returns:
        (0, text) on success,
        (1, error_text) when the BMC returns a non-zero completion code
            (e.g. absent FRU), or
        None when the FRU format is unsupported/invalid and should fall back
            to `ipmitool`.
    """
    cc, info = device.send_raw(
        IPMI_NETFN_STORAGE, IPMI_CMD_GET_FRU_AREA_INFO, bytes((fru_id,))
    )
    if cc in (0x81, 0xC0):
        # Transient FRU/BMC busy: let ipmitool's built-in retry handle it.
        return None
    if cc != 0:
        return 1, 'FRU Device Description : FRU {} (rsp=0x{:02x})'.format(fru_id, cc)
    if len(info) < 3:
        return None
    area_size = info[0] | (info[1] << 8)
    word_access = bool(info[2] & 0x01)
    if word_access or area_size < 8 or area_size > FRU_MAX_AREA_SIZE:
        return None

    cc, hdr = _read_fru_bytes(device, fru_id, 0, 8)
    if cc in (0x81, 0xC0):
        return None
    if cc != 0:
        return (1, 'Unable to read FRU {} header (rsp=0x{:02x})'.format(fru_id, cc)) if cc else None
    if hdr is None or (hdr[0] & 0x0F) != 1 or (sum(hdr) & 0xFF) != 0:
        return None

    lines = []
    board_off = hdr[3] * 8
    if board_off:
        cc, board_area = _read_fru_area(device, fru_id, board_off, area_size)
        if cc in (0x81, 0xC0):
            return None
        if cc != 0:
            return (1, 'Unable to read FRU {} board area (rsp=0x{:02x})'.format(fru_id, cc)) if cc else None
        if board_area is None:
            return None
        board_fields = _parse_fru_area(board_area, 6, _BOARD_FIELDS)
        if board_fields is None:
            return None
        for label, value in board_fields:
            lines.append(' {:<21s} : {}'.format(label, value))

    product_off = hdr[4] * 8
    if product_off:
        cc, product_area = _read_fru_area(device, fru_id, product_off, area_size)
        if cc in (0x81, 0xC0):
            return None
        if cc != 0:
            return (1, 'Unable to read FRU {} product area (rsp=0x{:02x})'.format(fru_id, cc)) if cc else None
        if product_area is None:
            return None
        product_fields = _parse_fru_area(product_area, 3, _PRODUCT_FIELDS)
        if product_fields is None:
            return None
        for label, value in product_fields:
            lines.append(' {:<21s} : {}'.format(label, value))

    if not lines:
        return None
    return 0, '\n'.join(lines)


def run_command(device, cmd):
    """Execute supported `ipmitool` commands directly over `device`.

    Returns `(exit_status, output)` when handled over `/dev/ipmi0`, or `None`
    when `cmd` is not supported directly or the kernel device is unavailable.
    """
    raw_args = parse_raw_command(cmd)
    if raw_args is not None:
        netfn, ipmi_cmd, data = raw_args
        try:
            cc, payload = device.send_raw(netfn, ipmi_cmd, data)
        except IpmiTransportError:
            return None
        if cc != 0:
            return 1, (
                'Unable to send RAW command '
                '(channel=0x0 netfn=0x{:02x} lun=0x0 cmd=0x{:02x} rsp=0x{:02x})'
                .format(netfn, ipmi_cmd, cc)
            )
        return 0, format_raw_payload(payload)

    fru_id = parse_fru_command(cmd)
    if fru_id is not None:
        try:
            return read_fru_text(device, fru_id)
        except IpmiTransportError:
            return None

    return None


def create_default_device():
    dev = IpmiDevice()
    atexit.register(dev.close)
    return dev
