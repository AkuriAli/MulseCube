from sensor_profile import SensorProfile
from sensor_measurement import SensorMeasurement
from drivers import esp32_serial_driver, mq8_esp32_driver


def _channel(device_address):
    """The ESP32 channel to read: the port's, if the MQ-8 sits in a numbered port, else the default."""
    if isinstance(device_address, dict) and device_address.get("adc_channel") is not None:
        return device_address["adc_channel"]
    return mq8_esp32_driver.MQ8_CHANNEL


def _read(device_address):
    # device_address is {"adc_channel": n} when the MQ-8 sits in a numbered port, else None.
    channel = _channel(device_address)
    voltage = esp32_serial_driver.read_channel(channel)
    ppm = mq8_esp32_driver.read_ppm(channel)

    result = {}
    if ppm is not None:
        result["hydrogen_ppm"] = ppm
    if voltage is not None:
        result["analog_voltage"] = round(voltage, 3)    # always shown: proves the wiring even before calibration
    return result or None


def _status(device_address):
    """A plain-words problem, or None if all is well."""
    voltage, reason = esp32_serial_driver.status(_channel(device_address))
    if voltage is None:
        return ("no readings from the ESP32 (" + reason + ")") if reason else \
               "the ESP32 isn't sending this analog channel"
    if voltage < 0.02:
        return ("the analog input reads 0 V. Usually the AO wire isn't reaching the ESP32 pin, "
                "or the grounds aren't joined.")
    if voltage > 3.25:
        return ("the analog input is at its maximum. The AO wire may be floating, or the signal "
                "is above 3.3 V.")
    if mq8_esp32_driver.RO_CLEAN_AIR is None:
        return ("readings in ppm need a one-time calibration in clean air: run "
                "'sudo python3 calibrate_mq8.py' and put the value it prints into RO_CLEAN_AIR in "
                "drivers/mq8_esp32_driver.py. Until then the live voltage is shown.")
    return None


PROFILE = SensorProfile(
    model="MQ-8",
    protocol="Analog via ESP32",
    is_analog=True,
    identifier_type="manual_gpio",
    identifier=None,
    read_fn=_read,
    works_without_pin=True,          # analog only: there is no GPIO pin to choose
    status_fn=_status,
    measurements=[
        SensorMeasurement("hydrogen_ppm", "ppm", 100, 10000),
        SensorMeasurement("analog_voltage", "V", 0, 3.3),
    ],
)
