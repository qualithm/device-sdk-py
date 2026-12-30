"""Example: send readings from a Qwiic sensor kit, and take commands for its display and button."""

import struct
import sys
import time

import machine

from qualithm_device import CredentialError, QualithmDeviceError, board

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from typing import TypeAlias

    from qualithm_device import Device

    Module: TypeAlias = "Climate | Motion | Button | Display"

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

#: The pins the kit's SDA (blue) and SCL (yellow) wires are on.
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
        """Hold the bus."""
        self._i2c = i2c

    def setup(self) -> None:
        """Do nothing: the sensor needs no setup."""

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
        """Hold the bus."""
        self._i2c = i2c
        self._last = (0.0, 0.0, 0.0)
        self._moves = 0

    def setup(self) -> None:
        """Start the sensor: all three axes on, high resolution, no half-updated values."""
        self._i2c.writeto_mem(self.ADDRESS, 0x20, b"\x57")
        self._i2c.writeto_mem(self.ADDRESS, 0x23, b"\x88")
        # The first reading is ready 7 samples after it starts.
        time.sleep(0.1)
        self._last = self._sample()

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
        """Hold the bus."""
        self._i2c = i2c
        self._presses = 0
        #: Whether the LED should be on, kept so that it survives a loose cable.
        self.lit: object = False

    def setup(self) -> None:
        """Set the LED as it was last asked for, and forget any click from before."""
        self.light()
        self._i2c.writeto_mem(self.ADDRESS, 0x03, b"\x00")

    def light(self) -> None:
        """Turn the LED on or off, as `lit` says."""
        self._i2c.writeto_mem(self.ADDRESS, 0x19, b"\xff" if self.lit else b"\x00")

    def clicked(self) -> bool:
        """Whether the button was clicked since the last call; the button remembers it."""
        if not self._i2c.readfrom_mem(self.ADDRESS, 0x03, 1)[0] & 0x02:
            return False
        self._i2c.writeto_mem(self.ADDRESS, 0x03, b"\x00")
        self._presses += 1
        return True

    def read(self) -> "dict[str, float]":
        """Give the clicks counted since the board started, and whether the LED is on."""
        return {"button_presses": self._presses, "button_light": 1 if self.lit else 0}


class Display:
    """A 128x32 SSD1306 display."""

    ADDRESS = 0x3C
    CAPABILITIES = ({"key": "message", "type": "enum", "options": MESSAGES},)

    def __init__(self, i2c: "machine.I2C") -> None:
        """Hold the bus."""
        self._i2c = i2c
        #: The message it should show, kept so that it survives a loose cable.
        self.message: object = MESSAGES[0]

    def setup(self) -> None:
        """Show the message last asked for: none, to begin with."""
        self.show()

    def show(self) -> None:
        """Show `message`, starting the display again in case it lost power."""
        # Only a kit with a display needs it: mip.install("ssd1306").
        from ssd1306 import SSD1306_I2C  # noqa: PLC0415  # pyright: ignore[reportMissingImports]

        screen = SSD1306_I2C(128, 32, self._i2c)
        if self.message != MESSAGES[0]:
            screen.text(str(self.message), 0, 12)
            screen.show()

    def read(self) -> "dict[str, float]":
        """Give the message's position in `MESSAGES`, once the display answers."""
        # The display's own no-operation command.
        self._i2c.writeto(self.ADDRESS, b"\x00\xe3")
        return {"message": MESSAGES.index(str(self.message))}


# ---------------------------------------------------------------------------
# The kit
# ---------------------------------------------------------------------------


class Kit:
    """Whichever modules are on the bus."""

    def __init__(self, i2c: "machine.I2C") -> None:
        """Find each module by its address."""
        found = i2c.scan()
        self.climate = Climate(i2c) if Climate.ADDRESS in found else None
        self.motion = Motion(i2c) if Motion.ADDRESS in found else None
        self.button = Button(i2c) if Button.ADDRESS in found else None
        self.display = Display(i2c) if Display.ADDRESS in found else None
        modules = (self.climate, self.motion, self.button, self.display)
        self._modules = [module for module in modules if module is not None]
        #: The modules that need setting up before their next use: all of them, to begin with.
        self._idle = list(self._modules)
        #: The modules a command has just changed, whose readings are due at once.
        self._changed: list[Module] = []

    def capabilities(self) -> "list[Mapping[str, object]]":
        """List what the modules found can do."""
        declared: list[Mapping[str, object]] = []
        for module in self._modules:
            declared.extend(module.CAPABILITIES)
        return declared

    def attempt(self, module: "Module", action: "Callable[[], object]") -> object:
        """Use one module, so that a loose cable costs its readings and no other module's.

        A module that lost its power forgets its settings, so one that failed is set up again.
        """
        try:
            if module in self._idle:
                module.setup()
                self._idle.remove(module)
            return action()
        except OSError as err:
            if module not in self._idle:
                self._idle.append(module)
                print("no answer from the", type(module).__name__, "module:", err)
            return None

    def take_commands(self, device: "Device") -> None:
        """Send the device's commands to the modules that take them."""
        button, display = self.button, self.display
        if button is not None:

            def set_light(on: object) -> None:
                button.lit = on
                self.attempt(button, button.light)
                self._changed.append(button)

            device.on_command("button_light", set_light)
        if display is not None:

            def set_message(message: object) -> None:
                display.message = message
                self.attempt(display, display.show)
                self._changed.append(display)

            device.on_command("message", set_message)

    def events(self) -> "dict[str, float]":
        """Give what just happened: a command carried out, a click or a move."""
        changed, self._changed = self._changed, []
        reading = self._read(changed)
        if self.button is not None and self.attempt(self.button, self.button.clicked):
            reading.update(self.button.read())
        if self.motion is not None and self.attempt(self.motion, self.motion.moved):
            reading.update(self.motion.read())
        return reading

    def read(self) -> "dict[str, float]":
        """Read every module that answers."""
        return self._read(self._modules)

    def _read(self, modules: "list[Module]") -> "dict[str, float]":
        reading = {}
        for module in modules:
            values = self.attempt(module, module.read)
            if isinstance(values, dict):
                reading.update(values)
        return reading


def step(kit: Kit, device: "Device", report: bool) -> None:
    """Send what just happened, and every reading when a report is due."""
    reading = kit.events()
    if report:
        reading.update(kit.read())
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
    except CredentialError as err:
        # Trying again can't help: the board stays at the prompt until it is claimed again.
        print("error:", err)
    except QualithmDeviceError as err:
        print("error:", err)
        # As main.py, this starts the board again, which gets it past Wi-Fi or a gateway that was
        # away for a while.
        sys.exit(1)


if __name__ == "__main__":
    main()
