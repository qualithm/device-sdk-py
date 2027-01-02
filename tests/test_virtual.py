import json
import os
import sys

import fake_gateway
import fake_gc
import fake_socket
import fake_time
from device_fakes import wire
from pico_case import NetCase, http

from qualithm_device import CredentialError, GatewayError, GatewayRefusedError, virtual

URL = "https://api.example.com"
# MicroPython has no tempfile.
STORE_PATH = "/tmp/qualithm-device-test-virtual-credential.json"  # noqa: S108
SETUP_PATH = "/tmp/qualithm-device-test-virtual-setup.json"  # noqa: S108
SETUP = {"provisioningUrl": URL, "claimCode": "qm_clm_x.y"}


def write_setup(setup):
    with open(SETUP_PATH, "w") as file:
        file.write(setup if isinstance(setup, str) else json.dumps(setup))


def read_back():
    with open(SETUP_PATH) as file:
        return json.loads(file.read())


def claim_body():
    request = fake_socket.sockets[0].written
    return json.loads(request.split(b"\r\n\r\n", 1)[1])


class Windows:
    """`sys` on a host with no file modes."""

    platform = "win32"


class VirtualCase(NetCase):
    """Patches the virtual device's clock and memory, and clears its files."""

    def setUp(self):
        super().setUp()
        self._host = (virtual.gc, virtual.time)
        virtual.gc = fake_gc
        virtual.time = fake_time
        virtual._uptime[0] = 0
        virtual._uptime[1] = 0
        self.clear()

    def tearDown(self):
        virtual.gc, virtual.time = self._host
        self.clear()
        super().tearDown()

    def clear(self):
        virtual.FlashStore(STORE_PATH).clear()
        for path in (SETUP_PATH, SETUP_PATH + ".tmp"):
            try:  # noqa: SIM105 -- MicroPython has no contextlib
                os.remove(path)
            except OSError:
                pass

    def store(self):
        return virtual.FlashStore(STORE_PATH)


class SystemInfoTest(VirtualCase):
    def test_reads_the_vital_signs_with_no_wifi(self):
        fake_time.ticks = 5500

        info = virtual.system_info()

        major, minor, patch = sys.implementation.version[:3]
        self.assertEqual(info["uptime_s"], 5)
        self.assertEqual(info["free_memory_bytes"], fake_gc.free)
        self.assertEqual(info["firmware_version"], major * 10000 + minor * 100 + patch)
        self.assertFalse("wifi_rssi_dbm" in info)

    def test_counts_uptime_from_the_first_read_on_a_host(self):
        virtual._uptime[1] = virtual._NOT_STARTED
        fake_time.ticks = 9000000

        first = virtual.system_info()["uptime_s"]
        fake_time.ticks += 5000

        self.assertEqual((first, virtual.system_info()["uptime_s"]), (0, 5))

    def test_counts_uptime_from_the_connect(self):
        fake_socket.response = http(200, json.dumps(wire("claim")["cases"][1]["body"]).encode())
        fake_time.ticks = 7000
        virtual.connect(URL, store=self.store(), claim_code="qm_clm_x.y")
        fake_time.ticks = 9000

        self.assertEqual(virtual.system_info()["uptime_s"], 2)

    def test_swings_the_stand_in_temperature_around_25(self):
        readings = []
        for seconds in (0, 150, 300, 450):
            fake_time.ticks = seconds * 1000
            readings.append(virtual.system_info()["chip_temperature_c"])

        self.assertEqual(readings, [26.5, 25.0, 23.5, 25.0])

    def test_declares_a_sensor_for_every_reading(self):
        declared = sorted(str(sensor["key"]) for sensor in virtual.SYSTEM_SENSORS)

        self.assertEqual(declared, sorted(virtual.system_info()))


class ComingBackTest(VirtualCase):
    def setUp(self):
        super().setUp()
        fake_socket.response = http(200, json.dumps(wire("claim")["cases"][1]["body"]).encode())
        virtual.connect(URL, store=self.store(), claim_code="qm_clm_x.y").close()
        fake_gateway.refuse = 0x87

    def test_waits_until_a_person_lets_it_back_in(self):
        waiting = {"status": "waiting", "secret": "qm_ret_1", "askAgainSeconds": 90}
        approved = {"status": "approved", "issued": {"secret": "qm_dsk_new"}}
        fake_socket.response = http(200, json.dumps({"data": waiting}).encode())

        def answered():
            fake_socket.response = http(200, json.dumps({"data": approved}).encode())
            if len(fake_time.slept) > 1:
                fake_gateway.refuse = None

        fake_time.on_sleep = answered
        device = virtual.connect(URL, store=self.store())

        self.assertEqual(fake_time.slept, [90, 0])
        self.assertEqual(device.credential.token, "qm_dsk_new")
        self.assertEqual(fake_gateway.connections[-1].pswd, "qm_dsk_new")

    def test_goes_on_waiting_through_failures(self):
        waiting = {"status": "waiting", "secret": "qm_ret_1", "askAgainSeconds": 90}
        approved = {"status": "approved", "issued": {"secret": "qm_dsk_new"}}
        fake_socket.response = http(200, json.dumps({"data": waiting}).encode())

        def step():
            # After the first wait: the platform is away, it approves, the gateway refuses the new
            # credential once more, and then accepts it.
            count = len(fake_time.slept)
            if count == 1:
                fake_socket.response = http(503, b'{"message": "away"}')
            elif count == 2:
                fake_socket.response = http(200, json.dumps({"data": approved}).encode())
            elif count == 4:
                fake_gateway.refuse = None

        fake_time.on_sleep = step
        device = virtual.connect(URL, store=self.store())

        self.assertEqual(fake_time.slept, [90, 900, 0, 60])
        self.assertEqual(device.credential.token, "qm_dsk_new")

    def test_goes_on_waiting_while_the_gateway_is_away(self):
        stored = self.store().load() or {}
        stored["returnSecret"] = "qm_ret_1"
        self.store().save(stored)
        # The platform is asked meanwhile, and has no news.
        fake_socket.response = http(409, b'{"message": "credential still works"}')
        attempts = []

        def away(*_args, **_kwargs):
            attempts.append(1)
            if len(attempts) < 3:
                raise GatewayError("failed to connect")
            return "device"

        saved = virtual._connect
        virtual._connect = away
        try:
            self.assertEqual(virtual.connect(URL, store=self.store()), "device")
            self.store().clear()
            attempts.clear()
            with self.assertRaises(GatewayError):
                virtual.connect(URL, store=self.store())
        finally:
            virtual._connect = saved
        self.assertEqual(fake_time.slept, [60, 60])

    def test_hears_from_the_platform_while_the_gateway_is_away(self):
        stored = self.store().load() or {}
        stored["returnSecret"] = "qm_ret_1"
        approved = {"status": "approved", "issued": {"secret": "qm_dsk_new"}}

        def away(*_args, **_kwargs):
            if (self.store().load() or {})["token"] == "qm_dsk_new":
                return "device"
            raise GatewayError("failed to connect")

        saved = virtual._connect
        virtual._connect = away
        try:
            self.store().save(stored)
            fake_socket.response = http(200, json.dumps({"data": approved}).encode())
            self.assertEqual(virtual.connect(URL, store=self.store()), "device")
            self.assertEqual(fake_time.slept, [0])
            self.store().save(stored)
            fake_socket.response = http(401, b'{"message": "device credentials are invalid"}')
            with self.assertRaises(CredentialError):
                virtual.connect(URL, store=self.store())
        finally:
            virtual._connect = saved

    def test_raises_when_there_is_nothing_to_wait_for(self):
        fake_socket.response = http(409, b'{"message": "credential still works"}')
        with self.assertRaises(GatewayRefusedError):
            virtual.connect(URL, store=self.store())
        self.assertEqual(fake_time.slept, [])


class ConnectTest(VirtualCase):
    def test_claims_as_virtual_and_publishes_system_info(self):
        claimed = wire("claim")["cases"][1]
        fake_socket.response = http(200, json.dumps(claimed["body"]).encode())

        device = virtual.connect(URL, store=self.store(), claim_code="qm_clm_x.y")
        device.publish_reading(virtual.system_info())

        self.assertEqual(claim_body(), {"code": "qm_clm_x.y", "virtual": True})
        self.assertEqual((self.store().load() or {})["token"], claimed["credential"]["token"])
        client = fake_gateway.connections[0]
        topic, payload = client.published[0]
        self.assertEqual(topic, "capabilities")
        declared = json.loads(payload)["capabilities"]
        topic, payload = client.published[1]
        self.assertEqual(topic, "telemetry")
        self.assertEqual(
            sorted(entry["config"]["metric"] for entry in declared),
            sorted(json.loads(payload)["metrics"]),
        )

    def test_uses_the_default_transport_and_store(self):
        fake_socket.response = http(200, json.dumps(wire("claim")["cases"][1]["body"]).encode())
        saved = virtual.DEFAULT_STORE_PATH
        virtual.DEFAULT_STORE_PATH = STORE_PATH
        try:
            virtual.connect(URL, claim_code="qm_clm_x.y")
        finally:
            virtual.DEFAULT_STORE_PATH = saved

        self.assertIsNotNone(self.store().load())


class FlashStoreTest(VirtualCase):
    def shared(self, path=STORE_PATH):
        # The bits that let the file's group or other accounts in.
        return os.stat(path)[0] & 0o077

    def test_saves_a_file_only_its_owner_can_read(self):
        self.store().save({"token": "t"})
        self.assertEqual(self.shared(), 0)
        self.assertEqual(self.store().load(), {"token": "t"})

    def test_does_not_reuse_a_temporary_file_left_by_a_crash(self):
        with open(STORE_PATH + ".tmp", "w") as file:
            file.write("{")
        virtual._shell("chmod 644 --", STORE_PATH + ".tmp")
        self.store().save({"token": "t"})
        self.assertEqual(self.shared(), 0)

    def test_limits_an_existing_file_to_its_owner_when_it_loads_it(self):
        self.store().save({"token": "t"})
        virtual._shell("chmod 644 --", STORE_PATH)
        self.assertEqual(self.store().load(), {"token": "t"})
        self.assertEqual(self.shared(), 0)

    def test_quotes_the_path_for_the_shell(self):
        path = STORE_PATH + " it's $(HOME)"
        store = virtual.FlashStore(path)
        try:
            store.save({"token": "t"})
            self.assertEqual(self.shared(path), 0)
        finally:
            store.clear()

    def test_still_saves_on_windows(self):
        saved = virtual.sys
        virtual.sys = Windows
        try:
            self.store().save({"token": "t"})
            self.assertEqual(self.store().load(), {"token": "t"})
        finally:
            virtual.sys = saved


class ReadSetupTest(VirtualCase):
    def test_reads_a_setup_with_no_wifi(self):
        write_setup(SETUP)

        self.assertEqual(virtual.read_setup(SETUP_PATH), SETUP)

    def test_names_what_is_wrong(self):
        for setup, reason in (
            ("not json", "isn't a JSON object"),
            ({"claimCode": "qm_clm_x.y"}, "no https provisioningUrl"),
            ({"provisioningUrl": "http://insecure"}, "no https provisioningUrl"),
            ({"provisioningUrl": URL, "claimCode": ""}, "isn't a string"),
        ):
            write_setup(setup)
            with self.assertRaises(virtual.SetupError) as caught:
                virtual.read_setup(SETUP_PATH)
            self.assertIn(reason, str(caught.exception))

    def test_points_at_the_deploy_command_when_missing(self):
        with self.assertRaises(virtual.SetupError) as caught:
            virtual.read_setup(SETUP_PATH)

        self.assertIn("qualithm deploy --virtual", str(caught.exception))


class StartTest(VirtualCase):
    def test_claims_and_forgets_the_claim_code(self):
        claimed = wire("claim")["cases"][1]
        fake_socket.response = http(200, json.dumps(claimed["body"]).encode())
        write_setup(SETUP)

        virtual.start(setup_path=SETUP_PATH, store=self.store())

        self.assertEqual(claim_body()["virtual"], True)
        self.assertEqual(read_back(), {"provisioningUrl": URL})

    def test_reconnects_with_the_stored_credential_after_the_claim(self):
        fake_socket.response = http(200, json.dumps(wire("claim")["cases"][1]["body"]).encode())
        write_setup(SETUP)
        virtual.start(setup_path=SETUP_PATH, store=self.store())
        requests = len(fake_socket.sockets)

        virtual.start(setup_path=SETUP_PATH, store=self.store())

        self.assertEqual(len(fake_socket.sockets), requests)
        self.assertEqual(len(fake_gateway.connections), 2)

    def test_fails_with_no_claim_code_and_nothing_stored(self):
        write_setup({"provisioningUrl": URL})

        with self.assertRaises(CredentialError):
            virtual.start(setup_path=SETUP_PATH, store=self.store())
