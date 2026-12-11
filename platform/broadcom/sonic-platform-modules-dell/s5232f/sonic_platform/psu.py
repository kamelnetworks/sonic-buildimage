#!/usr/bin/env python

########################################################################
# DellEMC S5232F 
#
# Module contains an implementation of SONiC Platform Base API and
# provides the PSUs' information which are available in the platform
#
########################################################################


try:
    import syslog
    import time

    from sonic_platform_base.psu_base import PsuBase
    from sonic_platform.ipmihelper import IpmiSensor, IpmiFru, drop_cached_sensor_reading
    from sonic_platform.fan import Fan
except ImportError as e:
    raise ImportError(str(e) + "- required module not found")


class Psu(PsuBase):
    """DellEMC Platform-specific PSU class"""

    # { PSU-ID: { Sensor-Name: Sensor-ID } }
    SENSOR_MAPPING = { 1: { "State": 0x31, "Current": 0x39,
                            "Power": 0x37, "Voltage": 0x38,
                            "Temperature": 0xc },
                       2: { "State": 0x32, "Current": 0x3F,
                            "Power": 0x3D, "Voltage": 0x3E,
                            "Temperature": 0xd } }
    # ( PSU-ID: FRU-ID }
    FRU_MAPPING = { 1: 1, 2: 2 }

    # A cold BMC may return invalid data or leave the presence bit clear
    # during the first poll. The lab saw the next present report about 15 s
    # after psud started. Retry only until this slot is seen present or the
    # startup deadline expires.
    STATE_PRESENT = 0x01
    STATE_READ_RETRY_DELAY = 1
    STATE_READ_RETRY_WINDOW = 20
    # The cold-boot absence report cleared about 8 s later in the lab.
    ABSENCE_DEBOUNCE_SECONDS = 9

    def __init__(self, psu_index):
        PsuBase.__init__(self)
        # PSU is 1-based in DellEMC platforms
        self.index = psu_index + 1
        self._state_presence_confirmed = False
        self._state_retry_start = time.monotonic()
        self._last_present_state = None
        self._absence_since = None
        self.state_sensor = IpmiSensor(self.SENSOR_MAPPING[self.index]["State"],
                                       is_discrete=True)
        self.voltage_sensor = IpmiSensor(self.SENSOR_MAPPING[self.index]["Voltage"])
        self.current_sensor = IpmiSensor(self.SENSOR_MAPPING[self.index]["Current"])
        self.power_sensor = IpmiSensor(self.SENSOR_MAPPING[self.index]["Power"])
        self.temp_sensor = IpmiSensor(self.SENSOR_MAPPING[self.index ]["Temperature"])
        self.fru = IpmiFru(self.FRU_MAPPING[self.index])

        self._fan_list.append(Fan(fan_index=self.index, psu_fan=True,
            dependency=self))

    def get_name(self):
        """
        Retrieves the name of the device

        Returns:
            string: The name of the device
        """
        return "PSU{}".format(self.index)

    def _log_suppressed_state(self, reason):
        raw = ' '.join('{:02x}'.format(byte) for byte in self.state_sensor.last_raw_reading)
        syslog.syslog(syslog.LOG_INFO, '{} {} suppressed non-present state, raw reply: {}'.format(
            self.get_name(), reason, raw or '<no reply>'))

    def _retry_startup_state(self, is_valid, state):
        deadline = self._state_retry_start + self.STATE_READ_RETRY_WINDOW
        logged = False
        while not (is_valid and state & self.STATE_PRESENT):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if not logged:
                self._log_suppressed_state('startup retry')
                logged = True
            time.sleep(min(self.STATE_READ_RETRY_DELAY, remaining))
            drop_cached_sensor_reading(self.state_sensor.id)
            is_valid, state = self.state_sensor.get_reading()
        return is_valid, state

    def _get_state_reading(self):
        """Return one debounced state for the PSU and its fan."""
        confirm_absence = (self._absence_since is not None
                           and time.monotonic() - self._absence_since >= self.ABSENCE_DEBOUNCE_SECONDS)
        if confirm_absence:
            # Multiple callers can see the same cached reply. Count only a
            # fresh BMC query after the debounce interval.
            drop_cached_sensor_reading(self.state_sensor.id)
        is_valid, state = self.state_sensor.get_reading()
        if not self._state_presence_confirmed:
            is_valid, state = self._retry_startup_state(is_valid, state)

        if is_valid and state & self.STATE_PRESENT:
            self._state_presence_confirmed = True
            self._last_present_state = state
            self._absence_since = None
        elif self._last_present_state is not None:
            if self._absence_since is None:
                self._absence_since = time.monotonic()
                self._log_suppressed_state('absence debounce')
            if not confirm_absence:
                return True, self._last_present_state
            self._last_present_state = None
            self._absence_since = None
        return is_valid, state

    def get_presence(self):
        """
        Retrieves the presence of the Power Supply Unit (PSU)

        Returns:
            bool: True if PSU is present, False if not
        """
        is_valid, state = self._get_state_reading()
        return bool(is_valid and state & self.STATE_PRESENT)

    def get_model(self):
        """
        Retrieves the part number of the PSU

        Returns:
            string: Part number of PSU
        """
        return self.fru.get_board_part_number()

    def get_serial(self):
        """
        Retrieves the serial number of the PSU

        Returns:
            string: Serial number of PSU
        """
        return self.fru.get_board_serial()

    def get_status(self):
        """
        Retrieves the operational status of the PSU

        Returns:
            bool: True if PSU is operating properly, False if not
        """
        status = False
        is_valid, state = self._get_state_reading()
        if is_valid:
           if (state == 0x01):
                status = True

        return status

    def get_voltage(self):
        """
        Retrieves current PSU voltage output

        Returns:
            A float number, the output voltage in volts,
            e.g. 12.1
        """
        is_valid, voltage = self.voltage_sensor.get_reading()
        if not is_valid:
            voltage = 0

        return float(voltage)

    def get_voltage_low_threshold(self):
        """
        Returns PSU low threshold in Volts
        """

        is_valid, low_threshold = self.voltage_sensor.get_threshold("LowerCritical")
        if not is_valid:
            low_threshold = 11.6
        low_threshold = "{:.2f}".format(low_threshold)

        return float(low_threshold)

    def get_voltage_high_threshold(self):
        """
        Returns PSU high threshold in Volts
        """

        is_valid, high_threshold = self.voltage_sensor.get_threshold("UpperCritical")
        if not is_valid:
            high_threshold = 12.8
        high_threshold = "{:.2f}".format(high_threshold)

        return float(high_threshold)

    def get_temperature(self):
        """
        Retrieves current temperature reading from thermal

        Returns:
            A float number of current temperature in Celsius up to
            nearest thousandth of one degree Celsius, e.g. 30.125
        """
        is_valid, temperature = self.temp_sensor.get_reading()
        if not is_valid:
            temperature = 0

        return float(temperature)

    def get_temperature_high_threshold(self):
        """
        Returns the high temperature threshold for PSU in Celsius
        """

        is_valid, high_threshold = self.temp_sensor.get_threshold("UpperCritical")
        if not is_valid:
            high_threshold = 105
        high_threshold = "{:.2f}".format(high_threshold)

        return float(high_threshold)

    def get_current(self):
        """
        Retrieves present electric current supplied by PSU

        Returns:
            A float number, electric current in amperes,
            e.g. 15.4
        """
        is_valid, current = self.current_sensor.get_reading()
        if not is_valid:
            current = 0

        return float(current)

    def get_power(self):
        """
        Retrieves current energy supplied by PSU

        Returns:
            A float number, the power in watts,
            e.g. 302.6
        """
        is_valid, power = self.power_sensor.get_reading()
        if not is_valid:
            power = 0

        return float(power)

    def get_powergood_status(self):
        """
        Retrieves the powergood status of PSU

        Returns:
            A boolean, True if PSU has stablized its output voltages and
            passed all its internal self-tests, False if not.
        """
        status = False
        is_valid, state = self._get_state_reading()
        if is_valid:
           if (state == 0x01):
                status = True

        return status

    def get_mfr_id(self):
        """
        Retrives the Manufacturer Id of PSU

        Returns:
            A string, the manunfacturer id.
        """
        return self.fru.get_board_mfr_id()

    def get_type(self):
        """
        Retrives the Power Type of PSU

        Returns :
            A string, PSU power type
        """
        info =  self.fru.get_board_product().split(',')
        if 'AC' in info : return 'AC'
        if 'DC' in info : return 'DC'
        return 'Unknown'
