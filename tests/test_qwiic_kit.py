"""The Qwiic kit example, against a scripted I2C bus."""
# pyright: reportArgumentType=false, reportOptionalMemberAccess=false

import struct
import sys
import unittest

sys.path.append("examples")

import qwiic_kit
from ssd1306 import SSD1306_I2C

from qualithm_device import CredentialError, GatewayError
from qualithm_device._capability import build_manifest

STATUS = 0x03
ACCELERATION = 0xA8


class Bus:
    """An I2C bus whose modules answer from registers a test sets."""

    def __init__(self, *addresses):
        self.addresses = list(addresses)
        self.memory = {STATUS: b"\x00", ACCELERATION: struct.pack("<hhh", 0, 0, 16000)}
        self.climate = climate(26214, 29360)
        #: The addresses that don't answer.
        self.unplugged = []

    def scan(self):
        return self.addresses

    def _answer(self, address):
        if address in self.unplugged:
            raise OSError(19)

    def writeto(self, address, data):
        self._answer(address)

    def readfrom(self, address, count):
        self._answer(address)
        return self.climate[:count]

    def writeto_mem(self, address, register, data):
        self._answer(address)
        self.memory[register] = data

    def readfrom_mem(self, address, register, count):
        self._answer(address)
        return self.memory[register][:count]


class Device:
    """A device that keeps its readings and command handlers."""

    def __init__(self):
        self.readings = []
        self.handlers = {}

    def on_command(self, key, handler):
        self.handlers[key] = handler

    def publish_reading(self, reading):
        self.readings.append(reading)


def climate(temperature, humidity):
    """What an SHT45 answers for two raw values."""
    data = b""
    for raw in (temperature, humidity):
        value = struct.pack(">H", raw)
        data += value + bytes([qwiic_kit.crc8(value)])
    return data


def full():
    bus = Bus(0x18, 0x3C, 0x44, 0x6F)
    return bus, qwiic_kit.Kit(bus)


class QwiicKitTest(unittest.TestCase):
    def setUp(self):
        self._system_info = qwiic_kit.board.system_info
        qwiic_kit.board.system_info = lambda: {"uptime_s": 1}

    def tearDown(self):
        qwiic_kit.board.system_info = self._system_info

    def test_the_checksum_matches_sensirions_example(self):
        self.assertEqual(qwiic_kit.crc8(b"\xbe\xef"), 0x92)

    def test_climate_converts_both_values(self):
        reading = qwiic_kit.Climate(Bus(0x44)).read()
        self.assertEqual(reading, {"temperature": 25.0, "humidity": 50.0})

    def test_climate_refuses_a_bad_checksum_in_either_value(self):
        good = climate(26214, 29360)
        for at in (2, 5):
            bus = Bus(0x44)
            bus.climate = good[:at] + bytes([good[at] ^ 1]) + good[at + 1 :]
            self.assertRaises(OSError, qwiic_kit.Climate(bus).read)

    def test_a_move_is_counted_once(self):
        bus = Bus(0x18)
        motion = qwiic_kit.Motion(bus)
        motion.setup()
        self.assertFalse(motion.moved())
        bus.memory[ACCELERATION] = struct.pack("<hhh", 8000, 0, 16000)
        self.assertTrue(motion.moved())
        self.assertFalse(motion.moved())
        self.assertEqual(
            motion.read(), {"accel_x": 0.5, "accel_y": 0.0, "accel_z": 1.0, "moves": 1}
        )

    def test_a_click_is_counted_once_and_a_press_alone_is_not(self):
        bus = Bus(0x6F)
        button = qwiic_kit.Button(bus)
        bus.memory[STATUS] = b"\x05"
        self.assertFalse(button.clicked())
        bus.memory[STATUS] = b"\x03"
        self.assertTrue(button.clicked())
        self.assertFalse(button.clicked())
        self.assertEqual(button.read(), {"button_presses": 1, "button_light": 0})

    def test_declares_only_the_modules_found(self):
        keys = [entry["key"] for entry in qwiic_kit.Kit(Bus(0x44)).capabilities()]
        self.assertEqual(keys, ["temperature", "humidity"])
        self.assertEqual(qwiic_kit.Kit(Bus()).capabilities(), [])

    def test_the_full_kit_declares_a_valid_manifest(self):
        manifest = build_manifest(full()[1].capabilities())
        self.assertEqual(len(manifest["capabilities"]), 9)

    def test_commands_reach_the_light_and_the_display(self):
        bus, kit = full()
        device = Device()
        kit.take_commands(device)
        device.handlers["button_light"](True)
        self.assertEqual(bus.memory[0x19], b"\xff")
        device.handlers["message"]("hello")
        self.assertEqual(SSD1306_I2C.shown, ["hello"])
        device.handlers["message"]("blank")
        self.assertEqual(SSD1306_I2C.shown, [])

    def test_a_command_is_reported_at_once(self):
        _, kit = full()
        device = Device()
        kit.take_commands(device)
        for on in (True, False):
            device.handlers["button_light"](on)
            qwiic_kit.step(kit, device, False)
            self.assertEqual(
                device.readings.pop(), {"button_presses": 0, "button_light": 1 if on else 0}
            )
        device.handlers["message"]("nice wave")
        qwiic_kit.step(kit, device, False)
        self.assertEqual(device.readings.pop(), {"message": 2})
        qwiic_kit.step(kit, device, False)
        self.assertEqual(device.readings, [])

    def test_a_command_survives_a_loose_cable(self):
        bus, kit = full()
        device = Device()
        kit.take_commands(device)
        bus.unplugged = [0x6F, 0x3C]
        device.handlers["button_light"](True)
        device.handlers["message"]("hello")
        self.assertFalse(0x19 in bus.memory)
        self.assertEqual(kit.events(), {})
        # Plugged back in, each takes up what it was last asked for.
        bus.unplugged = []
        kit.events()
        self.assertEqual(bus.memory[0x19], b"\xff")
        reading = kit.read()
        self.assertEqual((reading["button_light"], reading["message"]), (1, 1))
        self.assertEqual(SSD1306_I2C.shown, ["hello"])

    def test_sends_an_event_at_once_and_everything_when_due(self):
        bus, kit = full()
        device = Device()
        qwiic_kit.step(kit, device, False)
        self.assertEqual(device.readings, [])
        bus.memory[STATUS] = b"\x02"
        qwiic_kit.step(kit, device, False)
        self.assertEqual(device.readings, [{"button_presses": 1, "button_light": 0}])
        qwiic_kit.step(kit, device, True)
        for metric in ("temperature", "accel_z", "moves", "button_presses", "uptime_s"):
            self.assertIn(metric, device.readings[1])

    def test_one_missing_module_costs_only_its_own_readings(self):
        for address, lost, kept in (
            (0x44, "temperature", "accel_z"),
            (0x18, "accel_z", "temperature"),
            (0x6F, "button_presses", "accel_z"),
            (0x3C, "message", "accel_z"),
        ):
            bus, kit = full()
            device = Device()
            bus.unplugged = [address]
            qwiic_kit.step(kit, device, True)
            self.assertFalse(lost in device.readings[0])
            self.assertIn(kept, device.readings[0])
            self.assertIn("uptime_s", device.readings[0])
            bus.unplugged = []
            qwiic_kit.step(kit, device, True)
            self.assertIn(lost, device.readings[1])

    def test_sets_up_the_accelerometer_again_when_it_is_plugged_back_in(self):
        bus, kit = full()
        device = Device()
        qwiic_kit.step(kit, device, True)
        bus.unplugged = [0x18]
        qwiic_kit.step(kit, device, False)
        # Off after losing power, and moved while it was away.
        bus.memory[0x20] = b"\x07"
        bus.memory[ACCELERATION] = struct.pack("<hhh", 16000, 0, 0)
        bus.unplugged = []
        qwiic_kit.step(kit, device, True)
        self.assertEqual(bus.memory[0x20], b"\x57")
        self.assertEqual(device.readings[-1]["accel_x"], 1.0)
        self.assertEqual(device.readings[-1]["moves"], 0)

    def _run_until(self, error):
        """Run the example on a board whose start fails, and say how it ended."""

        class Machine:
            Pin = staticmethod(lambda pin: pin)
            I2C = staticmethod(lambda bus, sda, scl: Bus())

        def start(capabilities):
            raise error

        saved = qwiic_kit.machine, qwiic_kit.board.start
        qwiic_kit.machine, qwiic_kit.board.start = Machine, start
        try:
            qwiic_kit.main()
        except SystemExit:
            return "started again"
        finally:
            qwiic_kit.machine, qwiic_kit.board.start = saved
        return "stopped"

    def test_a_refused_credential_stops_at_the_prompt(self):
        # MicroPython answers sys.exit in main.py by running it again.
        self.assertEqual(self._run_until(CredentialError("no longer accepted")), "stopped")

    def test_a_gateway_that_is_away_starts_the_board_again(self):
        self.assertEqual(self._run_until(GatewayError("couldn't connect")), "started again")


if __name__ == "__main__":
    unittest.main()
