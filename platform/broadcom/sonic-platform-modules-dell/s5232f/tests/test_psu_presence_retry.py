"""PSU presence must not treat a not-yet-ready BMC as an absent PSU (#283).

psud logs "PSU1 is not present" at ERR on the first poll if the Dell PSU
get_presence() returns False. On the S5232F the first ipmitool sensor read
after boot can fail while the BMC/KCS is still coming up; the next psud poll
reads the PSU as present. Retry an invalid state-sensor reply before calling
the PSU absent.
"""
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

MODULE_DIR = Path(__file__).resolve().parents[1]
IPMIHELPER = MODULE_DIR.parent / 'common' / 'ipmihelper.py'


def load_psu_module():
    package = types.ModuleType('sonic_platform')
    package.__path__ = [str(MODULE_DIR / 'sonic_platform')]
    with patch.dict(sys.modules, {'sonic_platform': package}):
        spec = importlib.util.spec_from_file_location('sonic_platform.ipmihelper', IPMIHELPER)
        ipmihelper = importlib.util.module_from_spec(spec)
        sys.modules['sonic_platform.ipmihelper'] = ipmihelper
        spec.loader.exec_module(ipmihelper)
        import sonic_platform.psu
        return sys.modules['sonic_platform.psu']


psu_module = load_psu_module()


class PsuPresenceRetryTest(unittest.TestCase):
    def test_transient_invalid_reading_is_retried(self):
        psu = psu_module.Psu(0)
        psu.state_sensor = MagicMock()
        psu.state_sensor.id = psu.SENSOR_MAPPING[psu.index]["State"]
        psu.state_sensor.get_reading.side_effect = [(False, 0), (True, 1)]

        with patch.object(psu_module.time, 'sleep') as sleep, \
                patch.object(psu_module, 'drop_cached_sensor_reading') as drop_cache:
            self.assertTrue(psu.get_presence())

        self.assertEqual(psu.state_sensor.get_reading.call_count, 2)
        drop_cache.assert_called_once_with(psu.state_sensor.id)
        sleep.assert_called_once_with(psu.STATE_READ_RETRY_DELAY)

    def test_all_invalid_readings_end_as_absent(self):
        psu = psu_module.Psu(0)
        psu.state_sensor = MagicMock()
        psu.state_sensor.id = psu.SENSOR_MAPPING[psu.index]["State"]
        psu.state_sensor.get_reading.side_effect = [(False, 0)] * psu.STATE_READ_ATTEMPTS

        with patch.object(psu_module.time, 'sleep') as sleep, \
                patch.object(psu_module, 'drop_cached_sensor_reading') as drop_cache:
            self.assertFalse(psu.get_presence())

        self.assertEqual(psu.state_sensor.get_reading.call_count, psu.STATE_READ_ATTEMPTS)
        self.assertEqual(drop_cache.call_count, psu.STATE_READ_ATTEMPTS - 1)
        self.assertEqual(sleep.call_count, psu.STATE_READ_ATTEMPTS - 1)

    def test_valid_absent_reading_is_not_retried(self):
        psu = psu_module.Psu(0)
        psu.state_sensor = MagicMock()
        psu.state_sensor.id = psu.SENSOR_MAPPING[psu.index]["State"]
        psu.state_sensor.get_reading.return_value = (True, 0)

        with patch.object(psu_module.time, 'sleep') as sleep, \
                patch.object(psu_module, 'drop_cached_sensor_reading') as drop_cache:
            self.assertFalse(psu.get_presence())

        psu.state_sensor.get_reading.assert_called_once_with()
        drop_cache.assert_not_called()
        sleep.assert_not_called()

    def test_persistent_invalid_after_valid_reading_does_not_retry(self):
        psu = psu_module.Psu(0)
        psu.state_sensor = MagicMock()
        psu.state_sensor.id = psu.SENSOR_MAPPING[psu.index]["State"]
        psu.state_sensor.get_reading.side_effect = [(True, 1), (False, 0), (False, 0)]

        with patch.object(psu_module.time, 'sleep') as sleep, \
                patch.object(psu_module, 'drop_cached_sensor_reading') as drop_cache:
            self.assertTrue(psu.get_presence())
            self.assertFalse(psu.get_presence())
            self.assertFalse(psu.get_presence())

        self.assertEqual(psu.state_sensor.get_reading.call_count, 3)
        drop_cache.assert_not_called()
        sleep.assert_not_called()

    def test_invalid_after_startup_window_does_not_retry(self):
        psu = psu_module.Psu(0)
        psu.state_sensor = MagicMock()
        psu.state_sensor.id = psu.SENSOR_MAPPING[psu.index]["State"]
        psu.state_sensor.get_reading.return_value = (False, 0)
        psu._state_retry_start -= psu.STATE_READ_RETRY_WINDOW + 1

        with patch.object(psu_module.time, 'sleep') as sleep, \
                patch.object(psu_module, 'drop_cached_sensor_reading') as drop_cache:
            self.assertFalse(psu.get_presence())

        psu.state_sensor.get_reading.assert_called_once_with()
        drop_cache.assert_not_called()
        sleep.assert_not_called()


if __name__ == '__main__':
    unittest.main()
