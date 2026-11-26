#!/bin/bash
# MulseCube update 13:
#   * An unplugged DS18B20 now disappears from the dashboard after ~10 s. Before, the program
#     waited for the Linux kernel to forget it, which takes minutes. A DS18B20 that fails to be
#     read 5 times in a row is treated as unplugged, and it comes back as soon as it answers again.
#   * I2C sensors (LTR390, DHT20): a single missed answer no longer counts as "not there"
#     (each address is tried twice).
#   * diagnose_i2c.py: a plain-words check of the I2C bus. Run:  python3 diagnose_i2c.py
#
# Run from inside your MulseCube folder:   bash apply_update_13.sh
set -e
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for f in sensor_monitor.py drivers/i2c_bus_driver.py; do
  [ -e "$f" ] || { echo "Can't find $f here. Put this script in your MulseCube folder."; exit 1; }
done
B="backup_before_update13_$(date +%Y%m%d_%H%M%S)"
mkdir -p "$B"; cp sensor_monitor.py "$B"/; cp drivers/i2c_bus_driver.py "$B"/
[ -e diagnose_i2c.py ] && cp diagnose_i2c.py "$B"/ || true

python3 - <<'INNERPY' || { echo "Patch failed - restoring your files."; cp "$B"/sensor_monitor.py .; cp "$B"/i2c_bus_driver.py drivers/; exit 1; }
import py_compile
def patch(path, old, new):
    s = open(path).read()
    if new in s:
        return
    assert s.count(old) == 1, f"{path}: expected text not found exactly once: {old[:50]!r}"
    open(path, "w").write(s.replace(old, new))

M = "sensor_monitor.py"
patch(M,
 "        self.misses = {}            # I2C / 1-Wire key -> consecutive checks where it didn't answer\n",
 "        self.misses = {}            # I2C / 1-Wire key -> consecutive checks where it didn't answer\n"
 "        self.ghosts = set()         # 1-Wire sensors removed as unplugged that the kernel still lists\n")
patch(M,
 "        for key, (profile, address) in present.items():\n            self.misses.pop(key, None)\n",
 "        for key in list(self.ghosts):\n"
 "            if key not in present:\n"
 "                self.ghosts.discard(key)        # the kernel forgot it too: it is really gone\n"
 "            elif ds18b20_driver.read_raw(key[1]) is not None:\n"
 "                self.ghosts.discard(key)        # it answers again: it was plugged back in\n"
 "            else:\n"
 "                del present[key]                # still listed, but dead: do not re-add it\n\n"
 "        for key, (profile, address) in present.items():\n            self.misses.pop(key, None)\n")
patch(M,
 "                if key[0] == \"gpio\":\n                    self.read_failures[key]",
 "                if key[0] in (\"gpio\", \"1wire\"):\n                    self.read_failures[key]")
patch(M,
 "                        self._remove(key, \"stopped responding\" if key in self.ever_read\n"
 "                                     else \"never responded\")\n",
 "                        self._remove(key, \"stopped responding\" if key in self.ever_read\n"
 "                                     else \"never responded\")\n"
 "                        if key[0] == \"1wire\":\n"
 "                            self.ghosts.add(key)\n")
I = "drivers/i2c_bus_driver.py"
patch(I,
 "        try:\n            bus.read_byte(address)\n            present.add(address)\n        except OSError:\n            continue\n\n    bus.close()\n    return present",
 "        for _attempt in range(2):       # one missed answer is not proof the sensor is gone\n"
 "            try:\n                bus.read_byte(address)\n                present.add(address)\n                break\n"
 "            except OSError:\n                time.sleep(0.02)\n\n    bus.close()\n    return present")
patch(I, "try:\n    import smbus2\n", "import time\n\ntry:\n    import smbus2\n")
for f in (M, I):
    py_compile.compile(f, doraise=True)
print("Patched.")
INNERPY
echo "Done. Restart the sensor program:  sudo systemctl restart mulsecube-main"
echo "Rollback: cp $B/sensor_monitor.py . ; cp $B/i2c_bus_driver.py drivers/"
