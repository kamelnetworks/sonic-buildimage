"""Hardware-free regression for kamelnetworks/sonic-buildimage#288.

The i801 and iSMT SMBus adapters can enumerate as i2c-0 and i2c-1 in either
order. The DIMM SPD is an ee1004 at 0x50 on i801 and must not be selected as
the system EEPROM, which is the 24c16 at 0x50 behind iSMT. Eeprom() selects by
the adapter and device names instead of the first bus number that has an
eeprom file.

Needs sonic-platform-common on PYTHONPATH, e.g. from the repository root:

    PYTHONPATH=src/sonic-platform-common python3 -m pytest \
        platform/broadcom/sonic-platform-modules-dell/s5232f/tests
"""
import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE_DIR = Path(__file__).resolve().parents[1]


def load_eeprom_module():
    package = types.ModuleType('sonic_platform')
    package.__path__ = [str(MODULE_DIR / 'sonic_platform')]
    with patch.dict(sys.modules, {'sonic_platform': package}):
        spec = importlib.util.spec_from_file_location(
            'sonic_platform.eeprom', MODULE_DIR / 'sonic_platform' / 'eeprom.py')
        module = importlib.util.module_from_spec(spec)
        sys.modules['sonic_platform.eeprom'] = module
        spec.loader.exec_module(module)
        return module


eeprom_module = load_eeprom_module()


class EepromSelectionTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(eeprom_module, 'I2C_DEVICES_DIR', str(self.root)))

    def add_adapter(self, bus, adapter_name, device_name=None):
        adapter = self.root / 'i2c-{}'.format(bus)
        adapter.mkdir()
        (adapter / 'name').write_text(adapter_name + '\n')
        if device_name is None:
            return
        device = adapter / '{}-0050'.format(bus)
        device.mkdir()
        (device / 'name').write_text(device_name + '\n')
        (device / 'eeprom').write_text('')

    def test_ismt_on_i2c1_when_i801_is_i2c0(self):
        self.add_adapter(0, 'SMBus I801 adapter at f000', 'ee1004')
        self.add_adapter(1, 'SMBus iSMT adapter at dfff0000', '24c16')

        self.assertEqual(
            eeprom_module._find_system_eeprom_path(),
            str(self.root / 'i2c-1' / '1-0050' / 'eeprom'))

    def test_ismt_on_i2c0_when_i801_is_i2c1(self):
        self.add_adapter(0, 'SMBus iSMT adapter at dfff0000', '24c16')
        self.add_adapter(1, 'SMBus I801 adapter at f000', 'ee1004')

        self.assertEqual(
            eeprom_module._find_system_eeprom_path(),
            str(self.root / 'i2c-0' / '0-0050' / 'eeprom'))

    def test_eeprom_constructor_uses_the_ismt_device(self):
        self.add_adapter(0, 'SMBus I801 adapter at f000', 'ee1004')
        self.add_adapter(1, 'SMBus iSMT adapter at dfff0000', '24c16')
        expected = str(self.root / 'i2c-1' / '1-0050' / 'eeprom')

        with patch.object(eeprom_module.eeprom_tlvinfo.TlvInfoDecoder,
                          '__init__', return_value=None), \
                patch.object(eeprom_module.Eeprom, 'read_eeprom', return_value=b''), \
                patch.object(eeprom_module.Eeprom,
                             'is_valid_tlvinfo_header', return_value=False):
            eeprom = eeprom_module.Eeprom()

        self.assertEqual(eeprom.eeprom_path, expected)

    def test_generic_at24_driver_name_is_accepted(self):
        self.add_adapter(0, 'SMBus I801 adapter at f000', 'ee1004')
        self.add_adapter(1, 'SMBus iSMT adapter at dfff0000', 'at24')

        self.assertEqual(
            eeprom_module._find_system_eeprom_path(),
            str(self.root / 'i2c-1' / '1-0050' / 'eeprom'))

    def test_ee1004_only_is_rejected(self):
        self.add_adapter(0, 'SMBus I801 adapter at f000', 'ee1004')

        self.assertIsNone(eeprom_module._find_system_eeprom_path())

    def test_unnamed_device_keeps_the_legacy_probe(self):
        self.add_adapter(0, 'SMBus I801 adapter at f000')
        device = self.root / 'i2c-0' / '0-0050'
        device.mkdir()
        (device / 'eeprom').write_text('')

        self.assertEqual(
            eeprom_module._find_system_eeprom_path(),
            str(self.root / 'i2c-0' / '0-0050' / 'eeprom'))


if __name__ == '__main__':
    unittest.main()
