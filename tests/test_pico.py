import json
import os
import sys

import fake_gateway
import fake_gc
import fake_socket
import fake_time
import fake_tls
import machine
import network
import ntptime
from device_fakes import wire
from pico_case import STORE_PATH, PicoCase, http

from qualithm_device import (
    CapabilityError,
    CredentialError,
    GatewayError,
    GatewayUnavailableError,
    SessionRefusedError,
    connect,
    pico,
)
from qualithm_device._roots import ROOTS

URL = "https://api.example.com"
JAN_21_2026 = 1768953600


class JoinWifiTest(PicoCase):
    def test_joins_and_sets_the_clock(self):
        pico.join_wifi("home", "secret")

        wlan = network.WLAN.instances[-1]
        self.assertTrue(wlan.is_active)
        self.assertEqual(wlan.interface, network.STA_IF)
        self.assertEqual(wlan.joined, ("home", "secret"))
        self.assertEqual(ntptime.calls, 1)

    def test_joins_wpa2_and_wpa3_networks_alike(self):
        pico.join_wifi("home", "secret")

        self.assertEqual(network.WLAN.instances[-1].security, network.WLAN.SEC_WPA2_WPA3)

    def test_keeps_the_driver_default_on_firmware_without_wpa3(self):
        saved = network.WLAN.SEC_WPA2_WPA3
        del network.WLAN.SEC_WPA2_WPA3
        try:
            pico.join_wifi("home", "secret")
        finally:
            network.WLAN.SEC_WPA2_WPA3 = saved

        wlan = network.WLAN.instances[-1]
        self.assertEqual(wlan.joined, ("home", "secret"))
        self.assertIsNone(wlan.security)

    def test_waits_while_the_network_connects(self):
        network.WLAN.statuses = [network.STAT_CONNECTING, network.STAT_CONNECTING, 3]

        pico.join_wifi("home", "secret")

        self.assertEqual(fake_time.slept, [0.2, 0.2])

    def test_skips_joining_when_already_connected(self):
        network.WLAN.connected = True

        pico.join_wifi("home", "secret")

        self.assertIsNone(network.WLAN.instances[-1].joined)
        self.assertEqual(ntptime.calls, 1)

    def test_names_why_the_network_refused(self):
        for status, reason in (
            (network.STAT_WRONG_PASSWORD, "wrong password"),
            (network.STAT_WRONG_PASSWORD, "WPA2 or WPA3 Personal"),
            (network.STAT_NO_AP_FOUND, "2.4 GHz"),
            (network.STAT_CONNECT_FAIL, "status -1"),
            (network.STAT_CONNECT_FAIL, "WPA2 or WPA3 Personal"),
        ):
            network.WLAN.statuses = [status]
            with self.assertRaises(pico.WifiError) as caught:
                pico.join_wifi("home", "secret", timeout_s=1)
            self.assertIn(reason, str(caught.exception))

    def test_joins_again_when_a_failed_status_passes(self):
        network.WLAN.statuses = [
            network.STAT_WRONG_PASSWORD,
            network.STAT_CONNECTING,
            network.STAT_GOT_IP,
        ]

        pico.join_wifi("home", "secret")

        self.assertEqual(network.WLAN.instances[-1].security, network.WLAN.SEC_WPA2_WPA3)
        self.assertEqual(ntptime.calls, 1)

    def test_gives_up_after_the_timeout(self):
        network.WLAN.statuses = [network.STAT_CONNECTING]

        with self.assertRaises(pico.WifiError) as caught:
            pico.join_wifi("home", "secret", timeout_s=1)

        self.assertIn("within 1 s", str(caught.exception))
        self.assertEqual(len(fake_time.slept), 5)

    def test_retries_ntp(self):
        ntptime.failures = 2

        pico.join_wifi("home", "secret")

        self.assertEqual(ntptime.calls, 3)

    def test_fails_when_ntp_never_answers(self):
        ntptime.failures = 3

        with self.assertRaises(pico.WifiError) as caught:
            pico.join_wifi("home", "secret")

        self.assertIn("clock", str(caught.exception))


class RequestTest(PicoCase):
    def test_sends_one_request_over_verified_tls(self):
        fake_socket.response = http(200, b'{"data": {}}')

        status, body = pico.Transport(timeout_s=5).request(
            "POST", URL + "/v1/provision/claim", {"content-type": "application/json"}, b'{"a": 1}'
        )

        self.assertEqual((status, body), (200, b'{"data": {}}'))
        sock = fake_socket.sockets[0]
        self.assertEqual(sock.address, ("api.example.com", 443))
        self.assertEqual(sock.timeout, 5)
        self.assertTrue(sock.closed)
        context, hostname = sock.wrapped
        self.assertEqual(hostname, "api.example.com")
        self.assertEqual(context.verify_mode, fake_tls.CERT_REQUIRED)
        self.assertEqual(context.cadata, ROOTS)
        self.assertIsNone(context.cert_chain)
        self.assertEqual(
            sock.written,
            b"POST /v1/provision/claim HTTP/1.1\r\nHost: api.example.com\r\nConnection: close\r\n"
            b"content-type: application/json\r\nContent-Length: 8\r\n\r\n"
            b'{"a": 1}',
        )

    def test_collects_memory_before_the_handshake(self):
        fake_socket.response = http(204)

        pico.Transport().request("GET", URL, {}, None)

        self.assertEqual(fake_gc.collections, 1)

    def test_takes_a_port_and_a_bare_host(self):
        fake_socket.response = http(204)

        status, body = pico.Transport(cadata="my-roots").request("GET", "https://h:8443", {}, None)

        self.assertEqual((status, body), (204, b""))
        self.assertEqual(fake_socket.sockets[0].address, ("h", 8443))
        self.assertTrue(fake_socket.sockets[0].written.startswith(b"GET / HTTP/1.1\r\n"))
        self.assertFalse(b"Content-Length" in fake_socket.sockets[0].written)
        self.assertEqual(fake_tls.contexts[0].cadata, "my-roots")

    def test_reads_a_chunked_body(self):
        fake_socket.response = (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"5\r\nhello\r\nc;ext=1\r\n, chunked w!\r\n0\r\nTrailer: x\r\n\r\n"
        )

        self.assertEqual(
            pico.Transport().request("GET", URL, {}, None), (200, b"hello, chunked w!")
        )

    def test_reads_to_the_end_without_a_length(self):
        fake_socket.response = b"HTTP/1.1 200 OK\r\nServer: x\r\n\r\n" + b"z" * 1200

        self.assertEqual(pico.Transport().request("GET", URL, {}, None), (200, b"z" * 1200))

    def test_refuses_plain_http(self):
        with self.assertRaises(OSError):
            pico.Transport().request("GET", "http://api.example.com", {}, None)
        self.assertEqual(fake_socket.sockets, [])

    def test_raises_oserror_when_unreachable_or_unverified(self):
        fake_socket.unreachable = OSError("EHOSTUNREACH")
        with self.assertRaises(OSError):
            pico.Transport().request("GET", URL, {}, None)

        fake_socket.unreachable = None
        fake_tls.handshake_error = OSError("ECONNRESET")
        with self.assertRaises(OSError):
            pico.Transport().request("GET", URL, {}, None)

        # MicroPython raises a certificate that doesn't verify as a ValueError.
        fake_tls.handshake_error = ValueError("The certificate is not correctly signed")
        with self.assertRaises(OSError) as caught:
            pico.Transport().request("GET", URL, {}, None)
        self.assertIn("couldn't verify api.example.com", str(caught.exception))
        self.assertTrue(all(sock.closed for sock in fake_socket.sockets))

    def test_raises_oserror_on_a_bad_port(self):
        with self.assertRaises(OSError):
            pico.Transport().request("GET", "https://h:port/", {}, None)

    def test_raises_oserror_on_a_malformed_response(self):
        for response in (
            b"",
            b"SSH-2.0\r\n\r\n",
            b"HTTP/1.1 abc OK\r\n\r\n",
            b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nshort",
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n",
        ):
            fake_socket.response = response
            with self.assertRaises(OSError):
                pico.Transport().request("GET", URL, {}, None)


class OpenTest(PicoCase):
    def test_opens_a_token_session_over_verified_tls(self):
        session = pico.Transport(timeout_s=5).open(
            "gw.example.com", 8883, "d", "d", "qm_dsk_abc", None, None, 60
        )

        client = fake_gateway.connections[0]
        self.assertEqual(
            (client.client_id, client.server, client.port, client.user, client.pswd),
            ("d", "gw.example.com", 8883, "d", "qm_dsk_abc"),
        )
        self.assertEqual(client.keepalive, 60)
        self.assertEqual((client.level, client.clean_start), (5, True))
        self.assertEqual(client.sock.timeout, 5)
        self.assertEqual(client.ssl.verify_mode, fake_tls.CERT_REQUIRED)
        self.assertEqual(client.ssl.cadata, ROOTS)
        self.assertIsNone(session.max_packet_size)

    def test_presents_a_certificate(self):
        pico.Transport().open("gw", 8883, "d", None, None, "key", "cert", 60)

        self.assertEqual(fake_gateway.connections[0].ssl.cert_chain, ("cert", "key"))

    def test_does_not_blame_the_gateway_for_an_unreadable_key(self):
        fake_tls.key_error = ValueError("invalid key")

        with self.assertRaises(ValueError):
            pico.Transport().open("gw", 8883, "d", None, None, "key", "cert", 60)

        self.assertTrue(fake_gateway.connections[-1].sock.closed)

    def test_raises_oserror_when_the_gateway_does_not_verify(self):
        fake_tls.handshake_error = ValueError("The certificate is not correctly signed")

        with self.assertRaises(OSError) as caught:
            pico.Transport().open("gw", 8883, "d", "d", "t", None, None, 60)

        self.assertIn("couldn't verify gw", str(caught.exception))

    def test_collects_memory_before_the_handshake(self):
        pico.Transport().open("gw", 8883, "d", "d", "t", None, None, 60)

        self.assertEqual(fake_gc.collections, 1)
        self.assertFalse(fake_gateway.connections[0].sock.closed)

    def test_closes_the_socket_of_a_failed_connect(self):
        for fail in ("handshake", "refuse"):
            fake_tls.handshake_error = ValueError("bad") if fail == "handshake" else None
            fake_gateway.refuse = 0x87 if fail == "refuse" else None

            with self.assertRaises(OSError):
                pico.Transport().open("gw", 8883, "d", "d", "t", None, None, 60)

            self.assertTrue(fake_gateway.connections[-1].sock.closed)

    def test_raises_oserror_when_refused(self):
        fake_gateway.refuse = 0x87

        with self.assertRaises(OSError) as caught:
            pico.Transport().open("gw", 8883, "d", "d", "bad", None, None, 60)

        self.assertIn("code 0x87", str(caught.exception))

    def test_names_the_causes_of_a_refusal(self):
        fake_gateway.refuse = 0x87

        with self.assertRaises(SessionRefusedError) as caught:
            pico.Transport().open("gw", 8883, "d", "d", "t", None, None, 60)

        self.assertEqual(
            str(caught.exception),
            "the gateway refused the device (code 0x87) because its credential is wrong or"
            " expired, or it is parked",
        )

    def test_names_the_plan_limit_the_gateway_gives(self):
        reason = b"team has reached its limit of 10 connected devices"
        fake_gateway.refuse = 0x97
        fake_gateway.connack = b"\x1f" + fake_gateway.text(reason)

        with self.assertRaises(SessionRefusedError) as caught:
            pico.Transport().open("gw", 8883, "d", "d", "t", None, None, 60)

        self.assertIn("(code 0x97: team has reached its limit of 10", str(caught.exception))

    def test_a_passing_failure_is_neither_a_refusal_nor_a_move(self):
        fake_gateway.refuse = 0x80

        with self.assertRaises(OSError) as caught:
            pico.Transport().open("gw", 8883, "d", "d", "t", None, None, 60)

        self.assertFalse(
            isinstance(caught.exception, (GatewayUnavailableError, SessionRefusedError))
        )
        self.assertIn("code 0x80", str(caught.exception))

    def test_raises_gateway_unavailable_when_the_gateway_may_have_moved(self):
        fake_gateway.refuse = 0x9D

        with self.assertRaises(GatewayUnavailableError):
            pico.Transport().open("gw", 8883, "d", "d", "t", None, None, 60)


class FlashStoreTest(PicoCase):
    def test_holds_nothing_at_first(self):
        self.assertIsNone(pico.FlashStore(STORE_PATH).load())

    def test_saves_and_loads(self):
        store = pico.FlashStore(STORE_PATH)

        store.save({"token": "a"})
        store.save({"token": "b"})

        self.assertEqual(pico.FlashStore(STORE_PATH).load(), {"token": "b"})
        with self.assertRaises(OSError):
            open(STORE_PATH + ".tmp").close()

    def test_keeps_the_last_credential_when_a_save_is_cut_short(self):
        store = pico.FlashStore(STORE_PATH)
        store.save({"token": "a"})
        with open(STORE_PATH + ".tmp", "w") as half_written:
            half_written.write('{"tok')

        self.assertEqual(store.load(), {"token": "a"})
        store.save({"token": "b"})
        self.assertEqual(store.load(), {"token": "b"})

    def test_clears(self):
        store = pico.FlashStore(STORE_PATH)
        store.save({"token": "a"})

        store.clear()
        store.clear()

        self.assertIsNone(store.load())

    def test_refuses_an_unreadable_file(self):
        for text in ("{not json", "[1]"):
            with open(STORE_PATH, "w") as file:
                file.write(text)
            with self.assertRaises(CredentialError):
                pico.FlashStore(STORE_PATH).load()


class SystemInfoTest(PicoCase):
    def test_reads_the_vital_signs(self):
        pico._uptime[0] = 0
        pico._uptime[1] = 0
        fake_time.ticks = 5500
        machine.ADC.reading = 14020
        network.WLAN.rssi = -48

        info = pico.system_info(pico.join_wifi("home", "secret"))

        major, minor, patch = sys.implementation.version[:3]
        self.assertEqual(info["uptime_s"], 5)
        self.assertEqual(info["chip_temperature_c"], 27.0)
        self.assertEqual(machine.ADC.channels, [4])
        self.assertEqual(info["wifi_rssi_dbm"], -48)
        self.assertEqual(info["firmware_version"], major * 10000 + minor * 100 + patch)
        self.assertEqual(info["free_memory_bytes"], fake_gc.free)
        self.assertEqual(fake_gc.collections, 1)

    def test_counts_uptime_across_the_tick_wrap(self):
        pico._uptime[0] = 0
        pico._uptime[1] = 0
        wlan = pico.join_wifi("home", "secret")
        info = {}
        for _ in range(3):
            fake_time.ticks = fake_time.ticks_add(fake_time.ticks, 400000000)
            info = pico.system_info(wlan)

        self.assertTrue(fake_time.ticks < 400000000)
        self.assertEqual(info["uptime_s"], 1200000)


class ConnectTest(PicoCase):
    """connect() end to end over the Pico adapters, with only the network faked."""

    def test_claims_stores_and_publishes_system_info(self):
        claimed = wire("claim")["cases"][1]
        fake_socket.response = http(200, json.dumps(claimed["body"]).encode())
        wlan = pico.join_wifi("home", "secret")

        device = pico.connect(URL, store=pico.FlashStore(STORE_PATH), claim_code="qm_clm_x.y")
        device.publish_reading(pico.system_info(wlan))

        stored = pico.FlashStore(STORE_PATH).load() or {}
        self.assertEqual(stored["token"], claimed["credential"]["token"])
        self.assertEqual(stored["broker"], claimed["credential"]["broker"])
        client = fake_gateway.connections[0]
        self.assertEqual(
            (client.server, client.user, client.pswd),
            ("gw.test-sg-sin-a.qualithm.com", "d", "qm_dsk_abc"),
        )
        topic, payload = client.published[0]
        self.assertEqual(topic, "capabilities")
        declared = json.loads(payload)["capabilities"]
        topic, payload = client.published[1]
        self.assertEqual(topic, "telemetry")
        self.assertEqual(
            sorted(entry["config"]["metric"] for entry in declared),
            sorted(json.loads(payload)["metrics"]),
        )

    def test_retries_a_refusal_until_the_gateway_accepts_the_board(self):
        fake_socket.response = http(200, json.dumps(wire("claim")["cases"][1]["body"]).encode())
        fake_gateway.refuse = 0x87
        light = pico.StatusLight()
        shown = []

        def slot_frees():
            shown.append(light.state)
            if len(fake_time.slept) == 2:
                fake_gateway.refuse = None

        fake_time.on_sleep = slot_frees

        device = pico.connect(
            URL, store=pico.FlashStore(STORE_PATH), claim_code="qm_clm_x.y", light=light
        )

        self.assertIsNotNone(device)
        self.assertEqual(len(fake_time.slept), 2)
        self.assertTrue(all(s >= 60 for s in fake_time.slept))
        self.assertEqual(shown, ["steady-red", "steady-red"])
        self.assertEqual(light.state, "q-once")
        # Claimed once; the retries reconnect with the stored credential.
        self.assertEqual(len(fake_gateway.connections), 3)

    def test_goes_on_waiting_to_come_back_while_the_gateway_is_away(self):
        fake_socket.response = http(200, json.dumps(wire("claim")["cases"][1]["body"]).encode())
        store = pico.FlashStore(STORE_PATH)
        pico.connect(URL, store=store, claim_code="qm_clm_x.y").close()
        fake_socket.unreachable = OSError("unreachable")
        with self.assertRaises(GatewayError):
            pico.connect(URL, store=store)
        self.assertEqual(fake_time.slept, [])

        stored = store.load() or {}
        stored["returnSecret"] = "qm_ret_1"
        store.save(stored)

        light = pico.StatusLight()
        shown = []

        def gateway_is_back():
            shown.append(light.state)
            if len(fake_time.slept) == 2:
                fake_socket.unreachable = None

        fake_time.on_sleep = gateway_is_back
        self.assertIsNotNone(pico.connect(URL, store=store, light=light))
        self.assertEqual(len(fake_time.slept), 2)
        self.assertEqual(shown, ["steady-red", "steady-red"])

    def test_learns_it_was_deleted_while_the_gateway_is_away(self):
        fake_socket.response = http(200, json.dumps(wire("claim")["cases"][1]["body"]).encode())
        store = pico.FlashStore(STORE_PATH)
        pico.connect(URL, store=store, claim_code="qm_clm_x.y").close()
        stored = store.load() or {}
        stored["returnSecret"] = "qm_ret_1"
        store.save(stored)
        fake_gateway.refuse = 0x80
        fake_socket.response = http(401, b'{"message": "device credentials are invalid"}')
        with self.assertRaises(CredentialError):
            pico.connect(URL, store=store)

    def test_stops_when_its_device_was_deleted(self):
        fake_socket.response = http(200, json.dumps(wire("claim")["cases"][1]["body"]).encode())
        store = pico.FlashStore(STORE_PATH)
        pico.connect(URL, store=store, claim_code="qm_clm_x.y").close()
        fake_gateway.refuse = 0x87
        fake_socket.response = http(401, b'{"message": "device credentials are invalid"}')

        with self.assertRaises(CredentialError):
            pico.connect(URL, store=store)

        self.assertEqual(len(fake_time.slept), 1)

    def test_declares_the_system_sensors_with_their_units(self):
        fake_socket.response = http(200, json.dumps(wire("claim")["cases"][1]["body"]).encode())
        own = {
            "key": "soil_moisture",
            "type": "sensor",
            "metric": "soil_moisture",
            "unit": "percent",
        }

        pico.connect(
            URL, store=pico.FlashStore(STORE_PATH), claim_code="qm_clm_x.y", capabilities=[own]
        )

        topic, payload = fake_gateway.connections[0].published[0]
        self.assertEqual(topic, "capabilities")
        self.assertEqual(
            json.loads(payload)["capabilities"],
            [
                {
                    "key": "uptime_s",
                    "type": "sensor",
                    "config": {"metric": "uptime_s", "unit": "seconds"},
                },
                {
                    "key": "free_memory_bytes",
                    "type": "sensor",
                    "config": {"metric": "free_memory_bytes", "unit": "bytes"},
                },
                {
                    "key": "chip_temperature_c",
                    "type": "sensor",
                    "config": {"metric": "chip_temperature_c", "unit": "celsius"},
                },
                {
                    "key": "wifi_rssi_dbm",
                    "type": "sensor",
                    "config": {"metric": "wifi_rssi_dbm", "unit": "dBm"},
                },
                {
                    "key": "firmware_version",
                    "type": "sensor",
                    "config": {"metric": "firmware_version"},
                },
                {
                    "key": "soil_moisture",
                    "type": "sensor",
                    "config": {"metric": "soil_moisture", "unit": "percent"},
                },
            ],
        )

    def test_refuses_a_capability_that_reuses_a_system_sensor_key(self):
        with self.assertRaises(CapabilityError):
            pico.connect(URL, capabilities=[{"key": "uptime_s", "type": "trigger"}])
        self.assertEqual(fake_gateway.connections, [])

    def test_renewal_replaces_the_stored_token(self):
        fixture = wire("renew")["token"]
        store = pico.FlashStore(STORE_PATH)
        store.save(fixture["current"])
        fake_socket.response = http(fixture["status"], json.dumps(fixture["body"]).encode())

        device = connect(
            URL,
            pico.Transport(),
            store,
            capabilities=pico.SYSTEM_SENSORS,
            broker_host="gw",
            now=lambda: JAN_21_2026,
        )

        self.assertIn(
            b"authorization: " + fixture["authorization"].encode(), fake_socket.sockets[0].written
        )
        self.assertEqual((store.load() or {})["token"], "qm_dsk_new")
        self.assertEqual(device.credential.token, "qm_dsk_new")
        self.assertEqual(fake_gateway.connections[0].pswd, "qm_dsk_new")

    def test_an_interrupted_renewal_leaves_a_working_token(self):
        fixture = wire("renew")["token"]
        store = pico.FlashStore(STORE_PATH)
        store.save(fixture["current"])
        fake_socket.response = b'HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\n{"da'

        device = connect(
            URL,
            pico.Transport(),
            store,
            capabilities=pico.SYSTEM_SENSORS,
            broker_host="gw",
            now=lambda: JAN_21_2026,
        )

        self.assertIsNotNone(device.renew_error)
        self.assertEqual(store.load(), fixture["current"])
        self.assertEqual(fake_gateway.connections[0].pswd, "qm_dsk_abc")


SETUP_PATH = "/tmp/qualithm-device-test-setup.json"  # noqa: S108 -- MicroPython has no tempfile


def write_setup(setup):
    with open(SETUP_PATH, "w") as file:
        file.write(setup if isinstance(setup, str) else json.dumps(setup))


def read_back():
    with open(SETUP_PATH) as file:
        return json.loads(file.read())


SETUP = {
    "provisioningUrl": URL,
    "wifi": {"ssid": "home", "passphrase": "secret"},
    "claimCode": "qm_clm_x.y",
}


class StartTest(PicoCase):
    """start() from the setup file `qualithm deploy` writes."""

    def tearDown(self):
        super().tearDown()
        for path in (SETUP_PATH, SETUP_PATH + ".tmp"):
            try:  # noqa: SIM105 -- MicroPython has no contextlib
                os.remove(path)
            except OSError:
                pass

    def test_joins_claims_and_forgets_the_claim_code(self):
        claimed = wire("claim")["cases"][1]
        fake_socket.response = http(200, json.dumps(claimed["body"]).encode())
        write_setup(SETUP)
        network.WLAN.rssi = -51

        device = pico.start(setup_path=SETUP_PATH, store=pico.FlashStore(STORE_PATH))
        device.publish_reading(pico.system_info())

        self.assertEqual(network.WLAN.instances[-1].joined, ("home", "secret"))
        stored = pico.FlashStore(STORE_PATH).load() or {}
        self.assertEqual(stored["token"], claimed["credential"]["token"])
        self.assertEqual(
            read_back(),
            {"provisioningUrl": URL, "wifi": {"ssid": "home", "passphrase": "secret"}},
        )
        _, payload = fake_gateway.connections[0].published[1]
        self.assertEqual(json.loads(payload)["metrics"]["wifi_rssi_dbm"], -51)

    def test_reconnects_with_the_stored_credential_after_the_claim(self):
        claimed = wire("claim")["cases"][1]
        fake_socket.response = http(200, json.dumps(claimed["body"]).encode())
        write_setup(SETUP)
        pico.start(setup_path=SETUP_PATH, store=pico.FlashStore(STORE_PATH))
        requests = len(fake_socket.sockets)

        pico.start(setup_path=SETUP_PATH, store=pico.FlashStore(STORE_PATH))

        self.assertEqual(len(fake_socket.sockets), requests)
        self.assertEqual(len(fake_gateway.connections), 2)

    def test_keeps_the_claim_code_when_wifi_fails(self):
        write_setup(SETUP)
        network.WLAN.statuses = [network.STAT_WRONG_PASSWORD]

        with self.assertRaises(pico.WifiError):
            pico.start(setup_path=SETUP_PATH, store=pico.FlashStore(STORE_PATH))
        self.assertEqual(read_back()["claimCode"], "qm_clm_x.y")

    def test_needs_a_claim_code_or_a_stored_credential(self):
        write_setup({"provisioningUrl": URL, "wifi": {"ssid": "home", "passphrase": "secret"}})

        with self.assertRaises(CredentialError):
            pico.start(setup_path=SETUP_PATH, store=pico.FlashStore(STORE_PATH))

    def test_names_a_missing_setup_file(self):
        with self.assertRaises(pico.SetupError) as caught:
            pico.read_setup(SETUP_PATH)
        self.assertIn("run `qualithm deploy`", str(caught.exception))

    def test_refuses_a_malformed_setup_file(self):
        wifi = {"ssid": "home", "passphrase": "secret"}
        for setup, reason in (
            ("{", "isn't a JSON object"),
            ("[1]", "isn't a JSON object"),
            ({"wifi": wifi}, "provisioningUrl"),
            ({"provisioningUrl": "http://plain", "wifi": wifi}, "provisioningUrl"),
            ({"provisioningUrl": URL}, "wifi ssid"),
            ({"provisioningUrl": URL, "wifi": {"ssid": "", "passphrase": "x"}}, "wifi ssid"),
            ({"provisioningUrl": URL, "wifi": {"ssid": "home"}}, "wifi ssid"),
            ({"provisioningUrl": URL, "wifi": wifi, "claimCode": 3}, "claimCode"),
            ({"provisioningUrl": URL, "wifi": wifi, "claimCode": ""}, "claimCode"),
        ):
            write_setup(setup)
            with self.assertRaises(pico.SetupError) as caught:
                pico.read_setup(SETUP_PATH)
            self.assertIn(reason, str(caught.exception))

    def test_system_info_reads_the_station_when_nothing_was_joined(self):
        pico._station[:] = []
        network.WLAN.rssi = -60

        self.assertEqual(pico.system_info()["wifi_rssi_dbm"], -60)


class StatusLightTest(PicoCase):
    """The board's LED, playing the device light states."""

    def lit_at(self, ms):
        fake_time.ticks = ms
        machine.Timer.instances[-1].fire()
        return machine.Pin.instances[-1].values[-1] == 1

    def test_starts_dark_on_the_onboard_led(self):
        light = pico.StatusLight()
        pin = machine.Pin.instances[-1]
        self.assertEqual((pin.name, pin.mode), ("LED", machine.Pin.OUT))
        self.assertEqual(pin.values, [0])
        self.assertEqual(light.state, "off")
        self.assertEqual(machine.Timer.instances[-1].period, pico.LIGHT_TICK_MS)

    def test_plays_a_state_from_its_start_and_writes_only_changes(self):
        light = pico.StatusLight()
        light.show("slow-pulse")
        self.assertTrue(self.lit_at(999))
        self.assertFalse(self.lit_at(1000))
        self.assertFalse(self.lit_at(1500))
        self.assertTrue(self.lit_at(2000))
        self.assertEqual(machine.Pin.instances[-1].values, [0, 1, 0, 1])

    def test_flashes_for_attention_on_a_one_colour_led(self):
        light = pico.StatusLight()
        light.show("steady-red")
        self.assertTrue(self.lit_at(0))
        self.assertFalse(self.lit_at(250))
        self.assertTrue(self.lit_at(500))

    def test_holds_attention_on_a_light_that_shows_red(self):
        light = pico.StatusLight("RED", mono=False)
        light.show("steady-red")
        self.assertTrue(self.lit_at(250))

    def test_reduced_motion_holds_a_pulse_still(self):
        light = pico.StatusLight(reduced=True)
        light.show("slow-pulse")
        self.assertTrue(self.lit_at(1500))

    def test_refuses_an_unknown_state(self):
        light = pico.StatusLight()
        with self.assertRaises(ValueError):
            light.show("blinking")
        self.assertEqual(light.state, "off")

    def test_close_stops_the_timer_and_turns_the_led_off(self):
        light = pico.StatusLight()
        light.show("steady")
        light.close()
        self.assertTrue(machine.Timer.instances[-1].stopped)
        self.assertEqual(machine.Pin.instances[-1].values[-1], 0)
        self.assertEqual(light.state, "off")


class StartLightTest(PicoCase):
    """What the LED shows as start() and connect() run."""

    def tearDown(self):
        super().tearDown()
        for path in (SETUP_PATH, SETUP_PATH + ".tmp"):
            try:  # noqa: SIM105 -- MicroPython has no contextlib
                os.remove(path)
            except OSError:
                pass

    def test_plays_q_once_after_a_claim_then_steady_after_a_reconnect(self):
        claimed = wire("claim")["cases"][1]
        fake_socket.response = http(200, json.dumps(claimed["body"]).encode())
        write_setup(SETUP)
        light = pico.StatusLight()
        pico.start(setup_path=SETUP_PATH, store=pico.FlashStore(STORE_PATH), light=light)
        self.assertEqual(light.state, "q-once")
        pico.start(setup_path=SETUP_PATH, store=pico.FlashStore(STORE_PATH), light=light)
        self.assertEqual(light.state, "steady")

    def test_shows_attention_when_wifi_fails(self):
        write_setup(SETUP)
        network.WLAN.statuses = [network.STAT_WRONG_PASSWORD]
        light = pico.StatusLight()
        with self.assertRaises(pico.WifiError):
            pico.start(setup_path=SETUP_PATH, store=pico.FlashStore(STORE_PATH), light=light)
        self.assertEqual(light.state, "steady-red")

    def test_shows_attention_when_the_connect_fails(self):
        write_setup({"provisioningUrl": URL, "wifi": {"ssid": "home", "passphrase": "secret"}})
        light = pico.StatusLight()
        with self.assertRaises(CredentialError):
            pico.start(setup_path=SETUP_PATH, store=pico.FlashStore(STORE_PATH), light=light)
        self.assertEqual(light.state, "steady-red")

    def test_drives_the_onboard_led_by_default_and_none_leaves_it_alone(self):
        write_setup(SETUP)
        network.WLAN.statuses = [network.STAT_WRONG_PASSWORD]
        with self.assertRaises(pico.WifiError):
            pico.start(setup_path=SETUP_PATH, store=pico.FlashStore(STORE_PATH))
        self.assertEqual(machine.Pin.instances[-1].name, "LED")
        machine.reset()
        network.WLAN.statuses = [network.STAT_WRONG_PASSWORD]
        with self.assertRaises(pico.WifiError):
            pico.start(setup_path=SETUP_PATH, store=pico.FlashStore(STORE_PATH), light=None)
        self.assertEqual(machine.Pin.instances, [])
