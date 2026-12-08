#!/usr/bin/env python

#############################################################################
# DellEmc S5248F
#
# Platform and model specific eeprom subclass, inherits from the base class,
# and provides the followings:
# - the eeprom format definition
# - specific encoder/decoder if there is special need
#############################################################################
try:
    import glob
    import os.path
    from sonic_eeprom import eeprom_tlvinfo
except ImportError as e:
    raise ImportError(str(e) + "- required module not found")


I2C_DEVICES_DIR = '/sys/bus/i2c/devices'
SYSTEM_EEPROM_ADDRESS = '0050'
ISMT_ADAPTER_PREFIX = 'SMBus iSMT adapter at '
SYSTEM_EEPROM_DEVICE_PREFIXES = ('24c16', 'at24')


def _read_sysfs(path):
    """Return a sysfs text attribute, or None when it is not available."""
    try:
        with open(path, 'r') as attr:
            return attr.read().strip()
    except (IOError, OSError):
        return None


def _is_system_eeprom_device(name):
    """Return True/False for a known system EEPROM/SPD driver, None if unknown."""
    if name is None:
        return None
    name = name.strip().lower()
    if name.startswith('ee1004'):
        return False
    return any(name.startswith(prefix) for prefix in SYSTEM_EEPROM_DEVICE_PREFIXES)


def _find_system_eeprom_path():
    """Find the system EEPROM by adapter and device name, not by bus number.

    The i801 and iSMT adapters swap i2c-0 and i2c-1 between boots. The DIMM
    SPD on i801 is an ee1004 at 0x50 and must not be mistaken for the 24c16
    system EEPROM behind iSMT.
    """
    adapters = set(glob.glob(os.path.join(I2C_DEVICES_DIR, 'i2c-*')))
    # Keep probing the old pair for minimal sysfs trees (and tests) where
    # globbing /sys/bus/i2c/devices is not useful.
    adapters.update(os.path.join(I2C_DEVICES_DIR, 'i2c-{}'.format(bus)) for bus in (0, 1))

    preferred = []
    accepted = []
    unnamed = []
    for adapter in sorted(adapters):
        adapter_dir = os.path.basename(adapter)
        try:
            bus = adapter_dir.split('-', 1)[1]
        except IndexError:
            continue
        device_dir = os.path.join(adapter, '{}-{}'.format(bus, SYSTEM_EEPROM_ADDRESS))
        eeprom_path = os.path.join(device_dir, 'eeprom')
        if not os.path.exists(eeprom_path):
            continue

        device_name_path = os.path.join(device_dir, 'name')
        device_name = (_read_sysfs(device_name_path)
                       if os.path.exists(device_name_path) else None)
        is_system = _is_system_eeprom_device(device_name)
        if is_system is False:
            continue
        if is_system is None:
            unnamed.append(eeprom_path)
            continue

        adapter_name_path = os.path.join(adapter, 'name')
        adapter_name = (_read_sysfs(adapter_name_path)
                        if os.path.exists(adapter_name_path) else '') or ''
        if adapter_name.startswith(ISMT_ADAPTER_PREFIX):
            preferred.append(eeprom_path)
        else:
            accepted.append(eeprom_path)

    if preferred:
        return preferred[0]
    if accepted:
        return accepted[0]
    if unnamed:
        return unnamed[0]
    return None


class Eeprom(eeprom_tlvinfo.TlvInfoDecoder):

    def __init__(self):
        self.eeprom_path = _find_system_eeprom_path()
        if self.eeprom_path is None:
            return
        super(Eeprom, self).__init__(self.eeprom_path, 0, '', True)
        self.eeprom_tlv_dict = dict()
        try:
            self.eeprom_data = self.read_eeprom()
        except:
            self.eeprom_data = "N/A"
            if os.geteuid() != 0:
                # The system EEPROM sysfs node is root-only, so a non-root
                # caller (e.g. 'show interfaces status' building a Chassis
                # via is_rj45_port) can't read it. Don't fail Chassis
                # creation; use the contents syseepromd publishes in STATE_DB.
                self.eeprom_tlv_dict = self._get_eeprom_tlv_dict_from_db()
                return
            raise RuntimeError("Eeprom is not Programmed")

        eeprom = self.eeprom_data

        if not self.is_valid_tlvinfo_header(eeprom):
            return

        total_length = (eeprom[9] << 8) | eeprom[10]
        tlv_index = self._TLV_INFO_HDR_LEN
        tlv_end = self._TLV_INFO_HDR_LEN + total_length

        while (tlv_index + 2) < len(eeprom) and tlv_index < tlv_end:
            if not self.is_valid_tlv(eeprom[tlv_index:]):
                break

            tlv = eeprom[tlv_index:tlv_index + 2
                         + eeprom[tlv_index + 1]]
            code = "0x%02X" % tlv[0]

            name, value = self.decoder(None, tlv)

            self.eeprom_tlv_dict[code] = value
            if eeprom[tlv_index] == self._TLV_CODE_CRC_32:
                break

            tlv_index += eeprom[tlv_index+1] + 2

    def serial_number_str(self):
        """
        Returns the serial number
        """
        (is_valid, results) = self.get_tlv_field(
                         self.eeprom_data, self._TLV_CODE_SERIAL_NUMBER)
        if not is_valid:
            return "N/A"
        return results[2].decode('ascii')

    def base_mac_addr(self, e):
        """
        Returns the base mac address found in the system EEPROM
        """
        (is_valid, t) = self.get_tlv_field(
                          self.eeprom_data, self._TLV_CODE_MAC_BASE)
        if not is_valid or t[1] != 6:
            return super(eeprom_tlvinfo.TlvInfoDecoder, self).switchaddrstr(t)

        return ":".join(["{:02x}".format(T) for T in t[2]]).upper()

    def modelstr(self):
        """
        Returns the Model name
        """
        (is_valid, results) = self.get_tlv_field(
                        self.eeprom_data, self._TLV_CODE_PRODUCT_NAME)
        if not is_valid:
            return "N/A"

        return results[2].decode('ascii')

    def part_number_str(self):
        """
        Returns the part number
        """
        (is_valid, results) = self.get_tlv_field(
                    self.eeprom_data, self._TLV_CODE_PART_NUMBER)
        if not is_valid:
            return "N/A"

        return results[2].decode('ascii')

    def serial_str(self):
        """
        Returns the servicetag number
        """
        (is_valid, results) = self.get_tlv_field(
                    self.eeprom_data, self._TLV_CODE_SERVICE_TAG)
        if not is_valid:
            return "N/A"

        return results[2].decode('ascii')

    def revision_str(self):
        """
        Returns the device revision
        """
        (is_valid, results) = self.get_tlv_field(
                    self.eeprom_data, self._TLV_CODE_DEVICE_VERSION)
        if not is_valid:
            return "N/A"

        return results[2].decode('ascii')

    def system_eeprom_info(self):
        """
        Returns a dictionary, where keys are the type code defined in
        ONIE EEPROM format and values are their corresponding values
        found in the system EEPROM.
        """
        return self.eeprom_tlv_dict

    def _get_eeprom_tlv_dict_from_db(self):
        """
        Returns the system EEPROM TLVs as published by syseepromd in
        STATE_DB (EEPROM_INFO table), keyed like system_eeprom_info().
        Used when the EEPROM device itself is not readable by the caller.
        """
        tlv_dict = dict()
        try:
            if self._redis_hget('EEPROM_INFO|State', 'Initialized') != '1':
                return tlv_dict
            keys = self.state_db.keys(self.state_db.STATE_DB,
                                      'EEPROM_INFO|0x*') or []
            for key in keys:
                code = int(key.split('|')[1], 16)
                value = self._redis_hget(key, 'Value')
                if value is None:
                    num = self._redis_hget(key, 'Num_vendor_ext')
                    if num:
                        value = self._redis_hget(
                            key, 'Value_{}'.format(int(num) - 1))
                if value is not None:
                    tlv_dict["0x%02X" % code] = value
        except Exception:
            pass
        return tlv_dict
