"""Example: send readings from a Qwiic sensor kit, and take commands for its display and button."""

import struct
import sys
import time

import machine

from qualithm_device import QualithmDeviceError, board

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable

    from qualithm_device import Device

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

#: The pins the kit's SDA (blue) and SCL (yellow) wires are on. An AtomS3 Lite's Grove port is 2, 1.
SDA_PIN = 4
SCL_PIN = 5
#: How long to wait between reads of the button and the accelerometer.
SAMPLE_S = 0.1
#: Every reading is sent once in this many samples; a click or a move is sent at once.
REPORT_EVERY = 100
#: The change in acceleration, in g on any axis, that counts as a move.
MOVE_G = 0.15
#: What the display can show. The first clears it.
MESSAGES = ("blank", "hello", "nice wave", "well shaken", "take a breath")

# ---------------------------------------------------------------------------
# Modules on the bus
# ---------------------------------------------------------------------------


def crc8(data: bytes) -> int:
    """Work out the checksum an SHT45 sends after each value."""
    crc = 0xFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc << 1) ^ 0x31 if crc & 0x80 else crc << 1
            crc &= 0xFF
    return crc


class Climate:
    """An SHT45 temperature and humidity sensor."""

    ADDRESS = 0x44
    CAPABILITIES = (
        {"key": "temperature", "type": "sensor", "metric": "temperature", "unit": "celsius"},
        {"key": "humidity", "type": "sensor", "metric": "humidity", "unit": "percent"},
    )

    def __init__(self, i2c: "machine.I2C") -> None:
        """Hold the bus; the sensor needs no setup."""
        self._i2c = i2c

    def read(self) -> "dict[str, float]":
        """Measure once at high precision, which takes under 10 ms."""
        self._i2c.writeto(self.ADDRESS, b"\xfd")
        time.sleep(0.01)
        data = self._i2c.readfrom(self.ADDRESS, 6)
        if crc8(data[0:2]) != data[2] or crc8(data[3:5]) != data[5]:
            raise OSError("sht45 checksum mismatch")
        temperature, humidity = struct.unpack(">HxHx", data)
        return {
            "temperature": round(175 * temperature / 65535 - 45, 2),
            # The sensor's own formula runs a little past both ends.
            "humidity": round(min(100, max(0, 125 * humidity / 65535 - 6)), 1),
        }


class Motion:
    """A LIS3DH accelerometer, at 100 readings a second and ±2 g."""

    ADDRESS = 0x18
    CAPABILITIES = (
        {"key": "accel_x", "type": "sensor", "metric": "accel_x", "unit": "g"},
        {"key": "accel_y", "type": "sensor", "metric": "accel_y", "unit": "g"},
        {"key": "accel_z", "type": "sensor", "metric": "accel_z", "unit": "g"},
        {"key": "moves", "type": "sensor", "metric": "moves"},
    )

    def __init__(self, i2c: "machine.I2C") -> None:
        """Start the sensor: all three axes on, high resolution, no half-updated values."""
        self._i2c = i2c
        i2c.writeto_mem(self.ADDRESS, 0x20, b"\x57")
        i2c.writeto_mem(self.ADDRESS, 0x23, b"\x88")
        # The first reading is ready 7 samples after it starts.
        time.sleep(0.1)
        self._last = self._sample()
        self._moves = 0

    def _sample(self) -> "tuple[float, ...]":
        raw = self._i2c.readfrom_mem(self.ADDRESS, 0xA8, 6)
        return tuple(round(value / 16000, 3) for value in struct.unpack("<hhh", raw))

    def moved(self) -> bool:
        """Whether any axis changed by more than `MOVE_G` since the last call."""
        last, self._last = self._last, self._sample()
        if max(abs(now - then) for now, then in zip(self._last, last)) <= MOVE_G:  # noqa: B905 -- MicroPython's zip takes no strict
            return False
        self._moves += 1
        return True

    def read(self) -> "dict[str, float]":
        """Give the latest acceleration, and the moves counted since the board started."""
        x, y, z = self._last
        return {"accel_x": x, "accel_y": y, "accel_z": z, "moves": self._moves}


class Button:
    """A SparkFun Qwiic Button, with its LED."""

    ADDRESS = 0x6F
    CAPABILITIES = (
        {"key": "button_presses", "type": "sensor", "metric": "button_presses"},
        {"key": "button_light", "type": "onoff"},
    )

    def __init__(self, i2c: "machine.I2C") -> None:
        """Turn the LED off and forget any click from before."""
        self._i2c = i2c
        self._presses = 0
        self.light(False)
        i2c.writeto_mem(self.ADDRESS, 0x03, b"\x00")

    def light(self, on: object) -> None:
        """Turn the LED on or off."""
        self._i2c.writeto_mem(self.ADDRESS, 0x19, b"\xff" if on else b"\x00")

    def clicked(self) -> bool:
        """Whether the button was clicked since the last call; the button remembers it."""
        if not self._i2c.readfrom_mem(self.ADDRESS, 0x03, 1)[0] & 0x02:
            return False
        self._i2c.writeto_mem(self.ADDRESS, 0x03, b"\x00")
        self._presses += 1
        return True

    def read(self) -> "dict[str, float]":
        """Give the clicks counted since the board started."""
        return {"button_presses": self._presses}


class Display:
    """A 128x32 SSD1306 display."""

    ADDRESS = 0x3C
    CAPABILITIES = ({"key": "message", "type": "enum", "options": MESSAGES},)

    def __init__(self, i2c: "machine.I2C") -> None:
        """Start the display, blank."""
        # Only a kit with a display needs it: mip.install("ssd1306").
        from ssd1306 import SSD1306_I2C  # noqa: PLC0415  # pyright: ignore[reportMissingImports]

        self._screen = SSD1306_I2C(128, 32, i2c)
        self.show(MESSAGES[0])

    def show(self, message: object) -> None:
        """Show one of `MESSAGES`."""
        self._screen.fill(0)
        if message != MESSAGES[0]:
            self._screen.text(str(message), 0, 12)
        self._screen.show()


# ---------------------------------------------------------------------------
# The kit
# ---------------------------------------------------------------------------


class Kit:
    """Whichever modules are on the bus."""

    def __init__(self, i2c: "machine.I2C") -> None:
        """Find each module by its address and start it."""
        found = i2c.scan()
        self.climate = Climate(i2c) if Climate.ADDRESS in found else None
        self.motion = Motion(i2c) if Motion.ADDRESS in found else None
        self.button = Button(i2c) if Button.ADDRESS in found else None
        self.display = Display(i2c) if Display.ADDRESS in found else None

    def capabilities(self) -> "list[dict[str, object]]":
        """List what the modules found can do."""
        declared = []
        for module in (self.climate, self.motion, self.button, self.display):
            if module is not None:
                declared.extend(module.CAPABILITIES)
        return declared

    def take_commands(self, device: "Device") -> None:
        """Send the device's commands to the modules that take them."""
        if self.button is not None:
            device.on_command("button_light", guarded(self.button.light))
        if self.display is not None:
            device.on_command("message", guarded(self.display.show))

    def events(self) -> "dict[str, float]":
        """Read the button and the accelerometer, and give what just happened."""
        reading = {}
        if self.button is not None and self.button.clicked():
            reading.update(self.button.read())
        if self.motion is not None and self.motion.moved():
            reading.update(self.motion.read())
        return reading

    def read(self) -> "dict[str, float]":
        """Read every sensor found."""
        reading = {}
        for module in (self.climate, self.motion, self.button):
            if module is not None:
                reading.update(module.read())
        return reading


def guarded(handler: "Callable[[object], None]") -> "Callable[[object], None]":
    """Wrap a command handler so a loose cable prints an error instead of ending the program."""

    def handle(value: object) -> None:
        try:
            handler(value)
        except OSError as err:
            print("command failed:", err)

    return handle


def step(kit: Kit, device: "Device", report: bool) -> None:
    """Send what just happened, and every reading when a report is due."""
    try:
        reading = kit.events()
        if report:
            reading.update(kit.read())
    except OSError as err:
        print("a module did not answer:", err)
        return
    if report:
        reading.update(board.system_info())
    if reading:
        device.publish_reading(reading)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def main() -> None:
    """Connect with the modules found, then report until interrupted."""
    kit = Kit(machine.I2C(0, sda=machine.Pin(SDA_PIN), scl=machine.Pin(SCL_PIN)))
    try:
        device = board.start(capabilities=kit.capabilities())
        kit.take_commands(device)
        while True:
            for sample in range(REPORT_EVERY):
                step(kit, device, sample == 0)
                device.poll()
                device.renew_if_due()
                time.sleep(SAMPLE_S)
    except KeyboardInterrupt:
        print("stopped")
    except QualithmDeviceError as err:
        print("error:", err)
        sys.exit(1)


if __name__ == "__main__":
    main()
