"""
Small building blocks used by the sensor monitor: turning "something was found"
into a Sensor object, and the dashboard questions for manually-added sensors.
"""
from sensor import Sensor
from drivers import esp32_serial_driver
from profile_registry import get_manual_registration_profiles, get_one_wire_profiles
import remote_selector

SKIP_OPTION = "Skip this port"
CANCEL_OPTION = "Cancel"

# GPIO number -> the pin's position on the 40-pin header, shown beside each choice
PHYSICAL_PIN = {2: 3, 3: 5, 4: 7, 14: 8, 15: 10, 17: 11, 18: 12, 27: 13, 22: 15, 23: 16,
                24: 18, 10: 19, 9: 21, 25: 22, 11: 23, 8: 24, 7: 26, 5: 29, 6: 31, 12: 32,
                13: 33, 19: 35, 16: 36, 26: 37, 20: 38, 21: 40}
NO_PIN_OPTION = "No DO wire - use the analog reading only"


def model_label(profile):
    return f"{profile.model} ({profile.protocol})"


def one_wire_label(profile):
    """How a 1-Wire sensor appears in the lists."""
    return f"{profile.model} (1-Wire)"


def one_wire_help(model, pin):
    """What to tell someone when a sensor they said was a 1-Wire one didn't answer."""
    return (f"No {model} answered on GPIO{pin}. Check that its DATA wire is on GPIO{pin}, that a "
            f"4.7 kOhm resistor joins DATA to 3.3 V, and that power and ground are right "
            f"(flat side towards you, legs down: GND, DATA, 3.3 V). Then unplug it and plug it "
            f"back in to try again.")


def build_1wire_sensor(profile, device_address):
    sensor = Sensor.digital(
        name=profile.model,
        family=profile.model,
        familycode=device_address.split("-")[0],
        protocol=profile.protocol,
        device_address=device_address,
    )
    sensor.apply_profile(profile)
    return sensor


def build_i2c_sensor(profile, address):
    sensor = Sensor.digital(
        name=profile.model,
        family=profile.model,
        familycode=hex(address),
        protocol=profile.protocol,
        device_address=address,
    )
    sensor.apply_profile(profile)
    return sensor


def build_gpio_sensor(profile, pin):
    """
    Sets up a sensor on a GPIO pin. Returns None if the pin couldn't be set up
    (for a DHT that means the kernel overlay failed to load).
    """
    if pin is None:
        if not profile.works_without_pin:
            return None
        address = None
    else:
        address = profile.resolve_address_fn(pin)
        if address is None:
            return None

    if profile.is_analog:
        sensor = Sensor.analog(name=profile.model, gnd=None, vcc=None, pincount=1)
    else:
        sensor = Sensor.digital(name=profile.model, family=profile.model,
                                familycode="", protocol=profile.protocol)

    sensor.device_address = address
    sensor.gpio_ports = [pin] if pin is not None else []
    sensor.apply_profile(profile)
    return sensor


def choose_manual_sensor(free_pins, ports=None):
    """
    Asks, on the dashboard, which model to add and where it is connected.
    Blocks until answered, so call it from a worker thread. Returns (profile, pin),
    or None if cancelled. For an analog-only sensor (MQ-8) `pin` is the ESP32 pin its
    analog wire is on; for the others it is the Pi's data pin. If `ports` is given
    (presence pins in use) the others are asked for a port instead, since each port
    already has its own data pin.
    """
    profiles = get_manual_registration_profiles()
    one_wire = get_one_wire_profiles()
    options = ([model_label(p) for p in profiles]
               + [one_wire_label(p) for p in one_wire]
               + [CANCEL_OPTION])

    choice = remote_selector.request_selection(
        request_id="manual-model",
        prompt="Add a sensor manually - which model?",
        options=options,
    )
    if choice is None or choice == CANCEL_OPTION:
        return None

    profile = next((p for p in profiles if model_label(p) == choice), None) \
        or next((p for p in one_wire if one_wire_label(p) == choice), None)
    if profile is None:
        return None

    if profile.works_without_pin:
        # An analog-only sensor: the Pi has no pin for it. What matters is which ESP32 pin its
        # analog wire is on, because that decides which channel gets read.
        esp32_options = [{"value": str(pin), "label": f"GPIO{pin}", "hint": f"ESP32 channel {channel}"}
                         for channel, pin in enumerate(esp32_serial_driver.ANALOG_PINS)]
        pin_choice = remote_selector.request_selection(
            request_id="manual-pin",
            prompt=f"Which ESP32 pin is the {profile.model}'s analog (AO) wire connected to?",
            options=esp32_options,
            kind="search",
        )
        if pin_choice is None or pin_choice == CANCEL_OPTION:
            return None
        return profile, int(pin_choice)

    if ports:
        by_label = {f"{p['name']} (GPIO{p['data']})": p["data"] for p in ports if p["data"] in free_pins}
        pin_choice = remote_selector.request_selection(
            request_id="manual-pin",
            prompt=f"Which port is the {profile.model} in?",
            options=list(by_label) + [CANCEL_OPTION],
        )
        if pin_choice is None or pin_choice == CANCEL_OPTION:
            return None
        return profile, by_label.get(pin_choice)

    pin_choice = remote_selector.request_selection(
        request_id="manual-pin",
        prompt=f"Which GPIO pin is the {profile.model}'s data wire connected to?",
        options=[str(p) for p in free_pins] + [CANCEL_OPTION],
    )
    if pin_choice is None or pin_choice == CANCEL_OPTION:
        return None
    return profile, int(pin_choice)
