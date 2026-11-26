#!/usr/bin/env python3
"""Checks the I2C bus and the LTR390 / DHT20 in plain words.  Run:  python3 diagnose_i2c.py
(Stop the sensor program first if you see 'busy' errors:  sudo systemctl stop mulsecube-main)"""
import os, sys
try:
    import smbus2
except ImportError:
    sys.exit("smbus2 is missing:  sudo pip install smbus2 --break-system-packages")

if not os.path.exists("/dev/i2c-1"):
    sys.exit("I2C is switched off. Run 'sudo raspi-config' > Interface Options > I2C > Yes, then reboot.")

bus = smbus2.SMBus(1)
found = []
for a in range(0x03, 0x78):
    try:
        bus.read_byte(a); found.append(a)
    except OSError:
        pass
print("Devices answering on I2C bus 1:", [hex(a) for a in found] or "none")
print("(DHT20 should be 0x38, LTR390 should be 0x53)\n")

if 0x53 in found:
    try:
        part = bus.read_byte_data(0x53, 0x06)
        ok = (part >> 4) == 0x0B
        print(f"LTR390 answers. Part ID register = {hex(part)} -> "
              + ("correct, the sensor is fine." if ok else "unexpected value, the sensor may be damaged or is not an LTR390."))
    except OSError as e:
        print("Address 0x53 answers but the sensor cannot be read:", e)
else:
    print("Nothing answers at 0x53, so the sensor itself is not reachable. Check, in this order:")
    print("  1. SDA to Pi pin 3 (GPIO2) and SCL to Pi pin 5 (GPIO3) - not swapped, wires pushed in firmly.")
    print("  2. VIN to 3.3 V (or 5 V for a board with a regulator) and GND to GND.")
    print("  3. Unplug everything else on the I2C bus except this sensor and try again.")
    print("  4. Wiggle the wires while running this again - a loose contact shows up as on/off answers.")
    if found:
        print("The bus itself works (other devices answered), so the problem is the sensor's wiring or the sensor.")
    else:
        print("Nothing at all answers, so also check the shared SDA/SCL/GND lines on the stripboard.")
