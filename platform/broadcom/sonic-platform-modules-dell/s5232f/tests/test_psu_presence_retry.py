"""PSU presence must not treat a not-yet-ready BMC as an absent PSU (#283).

The first psud poll must allow the BMC time to report presence, including
when the first few responses are invalid or have the presence bit clear.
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
        return sys.modules['sonic_platform.psu'], ipmihelper


psu_module, ipmihelper = load_psu_module()


class PsuPresenceRetryTest(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.enterContext(patch.object(psu_module.time, 'monotonic', side_effect=lambda: self.now))
        self.sleep = self.enterContext(patch.object(psu_module.time, 'sleep', side_effect=self.advance))
        self.drop_cache = self.enterContext(patch.object(psu_module, 'drop_cached_sensor_reading'))
        self.syslog = self.enterContext(patch.object(psu_module.syslog, 'syslog'))

    def advance(self, seconds):
        self.now += seconds

    def test_transient_invalid_reading_is_retried(self):
        psu = psu_module.Psu(0)
        with patch.object(ipmihelper, 'get_ipmitool_raw_output', side_effect=[
                [0, 0xe0, 0, 0x80], [0, 0xe0, 0, 0x80], [0, 0xc0, 1, 0x80]
        ]) as raw_read:
            self.assertTrue(psu.get_presence())

        self.assertEqual(raw_read.call_count, 3)
        self.assertEqual(self.drop_cache.call_count, 2)
        self.assertEqual(self.sleep.call_count, 2)
        self.syslog.assert_called_once_with(
            psu_module.syslog.LOG_NOTICE, 'PSU1 startup retry suppressed non-present state, raw reply: 00 e0 00 80')

    def test_first_poll_waits_for_late_presence(self):
        psu = psu_module.Psu(0)
        self.now = 5
        with patch.object(psu.state_sensor, 'get_reading', side_effect=[
                (True, 0), (False, 0), (False, 0), (True, 0), (False, 0),
                (False, 0), (True, 0), (True, 0), (False, 0), (False, 0), (True, 1)
        ]) as read:
            self.assertTrue(psu.get_presence())
            self.assertEqual(self.now, 15)
            self.assertEqual(read.call_count, 11)
            self.assertEqual(self.drop_cache.call_count, 10)

    def test_startup_absence_expires_at_deadline(self):
        for state in [(False, 0), (True, 0)]:
            with self.subTest(state=state):
                self.now = 0
                self.sleep.reset_mock()
                self.drop_cache.reset_mock()
                psu = psu_module.Psu(0)
                self.now = psu.STATE_READ_RETRY_WINDOW - 1.5
                with patch.object(psu.state_sensor, 'get_reading', return_value=state) as read:
                    self.assertFalse(psu.get_presence())
                    self.assertEqual(self.now, psu.STATE_READ_RETRY_WINDOW)
                    self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [1, 0.5])
                    self.assertEqual(self.drop_cache.call_count, 2)
                    self.assertFalse(psu.get_presence())
                    self.assertEqual(read.call_count, 4)
                    self.assertEqual(self.drop_cache.call_count, 2)

    def test_present_absent_present_flap_keeps_the_last_present_state(self):
        psu = psu_module.Psu(0)
        with patch.object(ipmihelper, 'get_ipmitool_raw_output', side_effect=[
            [0, 0xc0, 1, 0x80], [0, 0xc0, 0, 0x80], [0, 0xc0, 0, 0x80],
            [0, 0xc0, 3, 0x80], [0, 0xc0, 3, 0x80],
        ]):
            self.now = 60  # A flap is debounced in steady state too.
            self.assertTrue(psu.get_presence())
            self.now = 61
            self.assertTrue(psu.get_presence())
            self.assertTrue(psu.get_powergood_status())
            self.now = 69
            # The next present reading cancels the debounce and its fault
            # state is visible immediately.
            self.assertFalse(psu.get_powergood_status())
            self.assertTrue(psu.get_presence())
        self.drop_cache.assert_not_called()
        self.sleep.assert_not_called()
        self.syslog.assert_called_once_with(
            psu_module.syslog.LOG_NOTICE, 'PSU1 absence debounce suppressed non-present state, raw reply: 00 c0 00 80')

    def test_sustained_removal_is_reported_on_a_fresh_read_after_debounce(self):
        psu = psu_module.Psu(0)
        with patch.object(psu.state_sensor, 'get_reading', return_value=(True, 1)) as read:
            self.assertTrue(psu.get_presence())
            read.return_value = (True, 0)
            self.now = 60
            self.assertTrue(psu.get_presence())
            self.assertTrue(psu.get_presence())
            self.now = 68
            self.assertTrue(psu.get_presence())
            self.drop_cache.assert_not_called()
            self.now = 69
            self.assertFalse(psu.get_presence())
            self.assertFalse(psu.get_presence())
        self.drop_cache.assert_called_once_with(psu.state_sensor.id)
        self.syslog.assert_called_once()
        self.sleep.assert_not_called()

    def test_invalid_after_startup_window_does_not_retry(self):
        psu = psu_module.Psu(0)
        psu.state_sensor = MagicMock()
        psu.state_sensor.id = psu.SENSOR_MAPPING[psu.index]["State"]
        psu.state_sensor.get_reading.return_value = (False, 0)
        psu._state_retry_start -= psu.STATE_READ_RETRY_WINDOW + 1

        self.assertFalse(psu.get_presence())

        psu.state_sensor.get_reading.assert_called_once_with()
        self.drop_cache.assert_not_called()
        self.sleep.assert_not_called()


if __name__ == '__main__':
    unittest.main()
