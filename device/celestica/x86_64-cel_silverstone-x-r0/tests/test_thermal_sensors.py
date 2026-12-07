"""Hardware-free regressions for Silverstone-X thermal sensor mapping (#263)."""
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch


def load_module(name, path, stubs):
    with patch.dict(sys.modules, stubs):
        fullname = 'sonic_platform.' + name
        spec = importlib.util.spec_from_file_location(fullname, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[fullname] = module
        spec.loader.exec_module(module)
    return module


def load_platform():
    root = Path(__file__).resolve().parents[1] / 'sonic_platform'

    class ThermalBase:
        pass

    class APIHelper:
        pass

    helper = types.ModuleType('sonic_platform.helper')
    helper.APIHelper = APIHelper
    logger = types.ModuleType('sonic_py_common')
    logger.logger = types.SimpleNamespace(Logger=lambda *args, **kwargs: None)
    base = types.ModuleType('sonic_platform_base.thermal_base')
    base.ThermalBase = ThermalBase
    chassis_base = types.ModuleType('sonic_platform_base.chassis_base')
    chassis_base.ChassisBase = ThermalBase
    fan_drawer = types.ModuleType('sonic_platform.fan_drawer')
    fan_drawer.FanDrawer = ThermalBase
    stubs = {
        'sonic_platform.helper': helper,
        'sonic_py_common': logger,
        'sonic_platform_base.thermal_base': base,
        'sonic_platform_base.chassis_base': chassis_base,
        'sonic_platform.fan_drawer': fan_drawer,
    }
    return (load_module('thermal', root / 'thermal.py', stubs),
            load_module('chassis', root / 'chassis.py', stubs))


thermal_module, chassis_module = load_platform()


class ThermalSensorsTest(unittest.TestCase):
    def make_thermal(self, name, temp='na'):
        # Avoid Thermal.__init__'s APIHelper/platform probing. Index != 0 uses
        # the module-level SDR cache populated by the first thermal.
        thermal = thermal_module.Thermal.__new__(thermal_module.Thermal)
        thermal.index = 1
        thermal._thermal_info = {'name': name, 'temp': temp}
        thermal.name = name
        return thermal

    def test_avdd_is_listed_and_core_sensor_is_dropped(self):
        names = [entry['name'] for entry in thermal_module.THERMAL_INFO]
        self.assertIn('I89_AVDD_Temp', names)
        self.assertNotIn('I89_CORE_Temp', names)
        self.assertEqual(chassis_module.NUM_THERMAL,
                         len(thermal_module.THERMAL_INFO))

    def test_avdd_reading_is_parsed(self):
        sdr = ['I89_AVDD_Temp      | 55.000     | degrees C  | ok    | na']
        with patch.object(thermal_module, 'temp_result', sdr):
            self.assertEqual(self.make_thermal('I89_AVDD_Temp').get_temperature(),
                             55.0)

    def test_missing_sensor_returns_none_not_zero(self):
        sdr = ['I89_AVDD_Temp      | 55.000     | degrees C  | ok    | na']
        with patch.object(thermal_module, 'temp_result', sdr):
            thermal = self.make_thermal('I89_CORE_Temp')
            self.assertIsNone(thermal.get_temperature())

    def test_sensor_disappearing_clears_the_previous_reading(self):
        sdr = ['I89_AVDD_Temp      | 55.000     | degrees C  | ok    | na']
        with patch.object(thermal_module, 'temp_result', sdr):
            thermal = self.make_thermal('I89_AVDD_Temp', temp='54.000')
            self.assertEqual(thermal.get_temperature(), 55.0)
        with patch.object(thermal_module, 'temp_result', []):
            self.assertIsNone(thermal.get_temperature())

    def test_unparseable_reading_returns_none(self):
        sdr = ['I89_AVDD_Temp      | na         | degrees C  | ns    | na']
        with patch.object(thermal_module, 'temp_result', sdr):
            self.assertIsNone(self.make_thermal('I89_AVDD_Temp').get_temperature())


if __name__ == '__main__':
    unittest.main()
