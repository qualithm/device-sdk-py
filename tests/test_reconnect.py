import json
import unittest

from device_fakes import FakeSession, FakeTransport, MemoryStore

from qualithm_device import (
    RECONNECT_FLOOR_MS,
    CredentialError,
    GatewayError,
    GatewayRefusedError,
    GatewayUnavailableError,
    PayloadTooLargeError,
    SessionRefusedError,
    connect,
)
from qualithm_device._backoff import REFUSED_FLOOR_MS
from qualithm_device._device import (
    READING_OVERHEAD_BYTES,
    RENEW_SPREAD_S,
    _batch_body,
    _batch_size,
    refused_check,
)
from qualithm_device._time import format_iso

URL = "https://api.example.com"
ZONE_API = "https://api.test-sg-sin-a.qualithm.com"
RENEW = "/v1/provision/credentials/renew"
RETURN = "/v1/provision/return"
T0 = 1767225600
#: An 11-minute credential, as the dev proof mints.
LIFETIME_S = 660
DAY_S = 86400
TEMPERATURE = {"key": "temperature", "type": "sensor", "metric": "temperature", "unit": "celsius"}
POWER = {"key": "power", "type": "onoff"}


class Clock:
    """A clock a test moves by hand."""

    def __init__(self, seconds):
        self.seconds = seconds

    def __call__(self):
        return self.seconds


class GatewaySession(FakeSession):
    """A session the gateway drops once the credential it opened with has expired."""

    def __init__(self, gateway, password):
        super().__init__()
        self.gateway = gateway
        self.password = password

    def check(self):
        if self.gateway.clock() >= self.gateway.expiry[self.password]:
            self.fail = True

    def publish(self, topic, payload, msg_id=None):
        self.check()
        if msg_id is not None:
            if self.gateway.unanswered:
                self.gateway.unanswered -= 1
                self.named.append((msg_id, payload))
                raise OSError("timed out")
            if self.gateway.answers:
                self.refusals.append(self.gateway.answers.pop(0))
        super().publish(topic, payload, msg_id)

    def poll(self):
        self.check()
        return super().poll()


class Gateway(FakeTransport):
    """A platform that renews tokens for another lifetime and refuses expired ones."""

    def __init__(self, clock, *, renews=True):
        super().__init__()
        self.clock = clock
        self.renews = renews
        self.expiry = {"qm_dsk_0": T0 + LIFETIME_S}
        self.refusals = 0
        #: Sessions to refuse before accepting one, as a team at its device limit sees.
        self.limit_refusals = 0
        #: Tokens a person revoked.
        self.revoked = set()
        #: The gateway a renewal names, if any.
        self.moved_to = ""
        #: The zone API a renewal names, if any.
        self.api_url = ""
        #: How long a renewed token lives.
        self.lifetime_s = LIFETIME_S
        #: The clock reading at each renewal request.
        self.requested_at = []
        #: The clock reading at each session refused as unavailable.
        self.refused_at = []
        #: Open sessions that take the manifest, then fail.
        self.flaky = False
        #: How many of the next readings get no answer, on any session.
        self.unanswered = 0
        #: The (code, reason) the next readings are refused with, on any session.
        self.answers = []
        #: What each API answers a device that asks to come back: a status, an envelope's `data`, an
        #: error, or a list of those in turn. By default the credential still works.
        self.checks = {}

    def request(self, method, url, headers, body):
        self.requests.append((method, url, headers, body))
        self.requested_at.append(self.clock())
        if url.endswith(RETURN):
            return self.check(url)
        if not self.renews:
            return 500, b"oops"
        secret = "qm_dsk_%d" % len(self.expiry)
        expires = self.clock() + self.lifetime_s
        self.expiry[secret] = expires
        body = {
            "success": True,
            "data": {
                "credential": {"id": "c", "kind": "token", "expiresAt": format_iso(expires)},
                "secret": secret,
            },
        }
        if self.moved_to:
            body["data"]["broker"] = {"host": self.moved_to, "port": 8883}
        if self.api_url:
            body["data"]["apiUrl"] = self.api_url
        return 201, json.dumps(body).encode()

    def check(self, url):
        answer = self.checks.get(url[: -len(RETURN)], 409)
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, int):
            return answer, b"{}"
        if isinstance(answer, dict):
            return 200, json.dumps({"data": answer}).encode()
        raise answer

    def open(self, host, port, client_id, username, password, key_pem, cert_pem, keepalive_s):  # noqa: PLR0917
        if self.refusals:
            self.refusals -= 1
            raise OSError("connection refused")
        if self.limit_refusals or password in self.revoked:
            self.limit_refusals = max(0, self.limit_refusals - 1)
            raise SessionRefusedError("the gateway refused the device (code 0x87)")
        if host in self.unavailable_hosts:
            self.refused_at.append(self.clock())
            raise GatewayUnavailableError("the gateway is unavailable (code 3)")
        if self.clock() >= self.expiry[password]:
            raise OSError("the gateway refused the session (code 0x80)")
        self.opened.append({"host": host, "password": password})
        session = (FlakySession if self.flaky else GatewaySession)(self, password)
        session.max_packet_size = self.max_packet_size
        self.sessions.append(session)
        return session


class FlakySession(GatewaySession):
    """A session that takes the manifest and fails everything after it."""

    def publish(self, topic, payload, msg_id=None):
        if topic != "capabilities":
            raise OSError("link down")
        super().publish(topic, payload, msg_id)

    def poll(self):
        raise OSError("link down")

    def subscribe(self, topic_filter):
        raise OSError("link down")


class DoneWatchingError(Exception):
    """Ends a reconnect loop the test has watched for long enough."""


def credential():
    return {
        "deviceId": "d",
        "teamId": "t",
        "scopeId": "s",
        "kind": "token",
        "token": "qm_dsk_0",
        "issuedAt": format_iso(T0),
        "expiresAt": format_iso(T0 + LIFETIME_S),
    }


class QuickStartTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock(T0)
        self.gateway = Gateway(self.clock)
        self.slept = []
        self.device = self.started(self.gateway)

    def started(self, gateway, **options):
        device = connect(
            URL,
            gateway,
            MemoryStore(credential()),
            capabilities=[TEMPERATURE, POWER],
            broker_host="gw",
            now=self.clock,
            **options,
        )
        device._sleep_ms = self.sleep
        return device

    def stop_buffering(self):
        """Start again with buffering off, so calls wait for the gateway."""
        self.gateway = Gateway(self.clock)
        self.device = self.started(self.gateway, buffer_bytes=0)

    def sleep(self, ms):
        self.slept.append(ms)
        if len(self.slept) > 10:
            raise AssertionError("reconnect never succeeded")

    def run_loop(self, minutes, each_minute=None):
        """The README quick start's loop, unchanged, a reading a minute."""
        for minute in range(minutes):
            if each_minute is not None:
                each_minute(minute)
            self.device.publish_reading({"temperature": 21.0})
            self.device.poll()
            self.device.renew_if_due()
            self.clock.seconds += 60

    def topics(self, session):
        return [topic for topic, _ in session.published]

    def readings(self):
        return sum(self.topics(session).count("telemetry") for session in self.gateway.sessions)

    def test_keeps_publishing_across_renewal_and_expiry(self):
        self.run_loop(40)
        self.assertEqual(self.readings(), 40)
        # Each renewal reopened the session on the new token before the old one expired.
        passwords = [opened["password"] for opened in self.gateway.opened]
        self.assertEqual(passwords, ["qm_dsk_0", "qm_dsk_1", "qm_dsk_2", "qm_dsk_3", "qm_dsk_4"])
        self.assertTrue(all(session.closed for session in self.gateway.sessions[:-1]))
        self.assertEqual(self.slept, [])
        for session in self.gateway.sessions:
            self.assertEqual(self.topics(session)[0], "capabilities")

    def test_renews_at_the_zone_api_each_renewal_names(self):
        self.gateway.api_url = ZONE_API
        self.run_loop(40)
        self.assertEqual(self.readings(), 40)
        urls = [url for _, url, _, _ in self.gateway.requests]
        # The first renewal goes to the configured URL, each later one to the API the last named.
        self.assertEqual(urls, [URL + RENEW] + [ZONE_API + RENEW] * 3)

    def test_reconnects_a_dropped_session_and_subscribes_again(self):
        self.stop_buffering()
        seen = []
        self.device.on_command("power", seen.append)
        self.device.subscribe("command/#")

        def drop(minute):
            if minute == 3:
                self.gateway.sessions[-1].fail = True
                self.gateway.refusals = 2

        self.run_loop(6, drop)
        self.assertEqual(self.readings(), 6)
        self.assertEqual(len(self.slept), 2)
        self.assertTrue(RECONNECT_FLOOR_MS <= self.slept[0] < 1000)
        self.assertTrue(RECONNECT_FLOOR_MS <= self.slept[1] < 2000)
        fresh = self.gateway.sessions[-1]
        self.assertEqual(len(self.gateway.sessions), 2)
        self.assertEqual(self.topics(fresh)[0], "capabilities")
        self.assertEqual(fresh.subscribed, ["command/#"])
        fresh.inbound = [("command/power", b'{"value":true}')]
        self.assertEqual(self.device.poll(), [])
        self.assertEqual(seen, [True])

    def test_keeps_a_refusal_and_retries_it_slowly_until_accepted(self):
        self.stop_buffering()
        seen = []

        def sleep(ms):
            seen.append(self.device.refusal)
            self.sleep(ms)

        self.device._sleep_ms = sleep
        self.gateway.sessions[-1].fail = True
        self.gateway.limit_refusals = 2

        self.run_loop(1)

        self.assertEqual(self.readings(), 1)
        self.assertEqual(len(self.slept), 2)
        self.assertTrue(all(ms >= REFUSED_FLOOR_MS for ms in self.slept))
        self.assertTrue(all(isinstance(refusal, GatewayRefusedError) for refusal in seen))
        self.assertIn("code 0x87", str(seen[0]))
        self.assertIsNone(self.device.refusal)
        self.assertEqual(len(self.gateway.sessions), 2)

    def test_republishes_the_redeclared_capabilities(self):
        self.device.declare_capabilities([POWER])
        self.gateway.sessions[-1].fail = True
        self.device.poll()
        _, manifest = self.gateway.sessions[-1].published[0]
        self.assertEqual(json.loads(manifest.decode())["capabilities"][0]["key"], "power")

    def test_asks_once_the_credential_expired_with_no_renewal(self):
        self.gateway.renews = False
        self.gateway.checks = {URL: 401}
        with self.assertRaises(CredentialError):
            self.run_loop(30)
        # Every reading before the expiry went out, then the gateway dropped the session.
        self.assertEqual(self.readings(), 11)
        self.assertIsNotNone(self.device.renew_error)
        self.assertEqual(len(self.gateway.sessions), 1)

    def test_reports_a_fresh_session_that_fails_too(self):
        self.stop_buffering()
        self.gateway.flaky = True
        self.gateway.sessions[-1].fail = True
        for call in (
            lambda: self.device.publish("telemetry", b""),
            lambda: self.device.subscribe("t"),
            self.device.poll,
        ):
            with self.assertRaises(GatewayError):
                call()
        self.assertEqual(self.slept, [])

    def test_a_closed_device_does_not_reconnect(self):
        self.device.close()
        self.assertFalse(self.device.renew_if_due())
        self.clock.seconds += LIFETIME_S * 2 // 3
        self.assertTrue(self.device.renew_if_due())
        self.assertEqual(len(self.gateway.sessions), 1)
        with self.assertRaises(GatewayError):
            self.device.poll()

    def test_follows_a_moved_gateway_on_reconnect(self):
        self.clock.seconds += 900  # old enough to renew early
        self.gateway.expiry["qm_dsk_0"] = T0 + 7200
        self.device.credential.expires_at = format_iso(T0 + 7200)
        self.gateway.moved_to = "gw2"
        self.gateway.unavailable_hosts = {"gw"}
        self.gateway.sessions[-1].fail = True
        self.device.poll()
        self.assertEqual(self.gateway.opened[-1]["host"], "gw2")
        self.assertEqual(self.device.credential.token, "qm_dsk_1")
        self.assertEqual(self.slept, [])

    def test_an_on_time_renewal_keeps_a_gateway_followed_on_reconnect(self):
        self.test_follows_a_moved_gateway_on_reconnect()
        self.clock.seconds += LIFETIME_S * 2 // 3
        self.assertTrue(self.device.renew_if_due())
        self.assertEqual(self.device.credential.token, "qm_dsk_2")
        self.assertEqual(self.gateway.opened[-1]["host"], "gw2")
        self.assertEqual(self.slept, [])

    def test_a_reconnect_that_renews_keeps_a_followed_gateway(self):
        self.test_follows_a_moved_gateway_on_reconnect()
        self.clock.seconds += LIFETIME_S * 2 // 3
        self.gateway.sessions[-1].fail = True
        self.device.poll()
        self.assertEqual(self.device.credential.token, "qm_dsk_2")
        self.assertEqual(self.gateway.opened[-1]["host"], "gw2")
        self.assertEqual(self.slept, [])

    def moved_at_connect(self):
        """A gateway that sends the device from `gw` to `gw2` as it connects."""
        self.clock.seconds = T0 + 900  # old enough to renew early, not yet due on time
        gateway = Gateway(self.clock)
        gateway.expiry["qm_dsk_0"] = T0 + 7200
        gateway.moved_to = "gw2"
        gateway.unavailable_hosts = {"gw"}
        stored = credential()
        stored["expiresAt"] = format_iso(T0 + 7200)
        store = MemoryStore(stored)
        device = connect(
            URL, gateway, store, capabilities=[TEMPERATURE], broker_host="gw", now=self.clock
        )
        device._sleep_ms = self.sleep
        return gateway, store, device

    def test_an_on_time_renewal_keeps_a_gateway_followed_at_connect(self):
        gateway, _, device = self.moved_at_connect()
        self.assertEqual(gateway.opened[-1]["host"], "gw2")
        self.clock.seconds += LIFETIME_S * 2 // 3
        self.assertTrue(device.renew_if_due())
        self.assertEqual(device.credential.token, "qm_dsk_2")
        self.assertEqual(gateway.opened[-1]["host"], "gw2")
        self.assertEqual(self.slept, [])

    def test_a_new_connect_tries_the_configured_host_first(self):
        gateway, store, device = self.moved_at_connect()
        device.close()
        gateway.unavailable_hosts = set()
        connect(URL, gateway, store, capabilities=[TEMPERATURE], broker_host="gw", now=self.clock)
        self.assertEqual(gateway.opened[-1]["host"], "gw")

    def watch_refusals(self, minutes):
        """Refuse every session as unavailable while the reconnect loop runs for `minutes`."""
        # Day-long tokens, so no renewal falls due on time while the gateway refuses.
        self.gateway.lifetime_s = 86400
        self.gateway.expiry["qm_dsk_0"] = T0 + 86400
        self.device.credential.expires_at = format_iso(T0 + 86400)
        self.gateway.unavailable_hosts = {"gw"}
        self.gateway.sessions[-1].fail = True

        def sleep(ms):
            self.slept.append(ms)
            if len(self.slept) == minutes:
                raise DoneWatchingError
            self.clock.seconds += 60

        self.device._sleep_ms = sleep
        with self.assertRaises(DoneWatchingError):
            self.device.poll()

    def test_renews_early_at_most_once_per_15_minutes_while_refused(self):
        self.stop_buffering()
        # The gateway stays down, and each renewal names it again.
        self.gateway.moved_to = "gw"
        self.clock.seconds += 900
        self.watch_refusals(60)
        start = T0 + 900
        self.assertEqual(
            self.gateway.requested_at, [start, start + 900, start + 1800, start + 2700]
        )
        self.assertEqual(self.device.credential.token, "qm_dsk_4")
        # Never straight back to the gateway that refused it: every refusal waits first.
        self.assertEqual(len(self.gateway.refused_at), len(self.slept))
        self.assertEqual(len(self.gateway.opened), 1)

    def test_spaces_failed_early_renewals_15_minutes_apart(self):
        self.stop_buffering()
        self.gateway.renews = False
        self.clock.seconds += 900
        self.watch_refusals(60)
        start = T0 + 900
        self.assertEqual(
            self.gateway.requested_at, [start, start + 900, start + 1800, start + 2700]
        )
        self.assertEqual(self.device.credential.token, "qm_dsk_0")


class DailyRenewalTest(unittest.TestCase):
    """A device on the platform's 30-day credential."""

    def setUp(self):
        self.clock = Clock(T0)
        self.gateway = Gateway(self.clock)
        self.gateway.lifetime_s = 30 * DAY_S
        self.gateway.expiry["qm_dsk_0"] = T0 + 30 * DAY_S
        stored = credential()
        stored["expiresAt"] = format_iso(T0 + 30 * DAY_S)
        self.store = MemoryStore(stored)

    def start(self, store=None):
        return connect(
            URL,
            self.gateway,
            store or self.store,
            capabilities=[TEMPERATURE],
            broker_host="gw",
            now=self.clock,
        )

    def stored_token(self):
        saved = self.store.load()
        assert saved is not None
        return saved["token"]

    def passwords(self):
        return [opened["password"] for opened in self.gateway.opened]

    def loop(self, device, seconds, step=600):
        """Run the README's loop for `seconds`, taking a reading every `step`."""
        taken = 0
        for _ in range(seconds // step):
            self.clock.seconds += step
            device.publish_reading({"temperature": taken})
            device.poll()
            device.renew_if_due()
            taken += 1
        return taken

    def stored_readings(self):
        found = 0
        for session in self.gateway.sessions:
            for topic, payload in session.published:
                if topic == "telemetry":
                    found += len(json.loads(payload.decode()).get("readings", [0]))
        return found

    def test_renews_every_day_and_keeps_every_reading(self):
        device = self.start()
        taken = self.loop(device, 10 * DAY_S)
        gaps = [
            later - earlier
            for earlier, later in zip([T0] + self.gateway.requested_at, self.gateway.requested_at)  # noqa: B905, RUF005 -- MicroPython
        ]
        self.assertTrue(8 <= len(gaps) <= 10)
        self.assertTrue(all(DAY_S <= gap <= DAY_S + RENEW_SPREAD_S + 600 for gap in gaps))
        self.assertEqual(self.stored_readings(), taken)
        self.assertEqual(self.stored_token(), device.credential.token)

    def test_comes_back_by_itself_after_25_days(self):
        self.start().close()
        self.clock.seconds += 25 * DAY_S
        device = self.start()
        device.publish_reading({"temperature": 1})
        # Past two thirds of the lifetime, it renews first.
        self.assertEqual(self.passwords(), ["qm_dsk_0", "qm_dsk_1"])
        self.assertEqual(self.stored_readings(), 1)

    def test_connects_first_with_days_left_then_spreads_renewing(self):
        self.clock.seconds += 5 * DAY_S
        device = self.start()
        self.assertEqual(self.gateway.requests, [])
        self.assertTrue(self.clock() <= device._renew_after < self.clock() + RENEW_SPREAD_S)
        device._renew_after = self.clock() + 3600
        self.loop(device, 3600 - 600)
        self.assertEqual(self.gateway.requests, [])
        self.loop(device, 600)
        self.assertEqual(len(self.gateway.requests), 1)

    def test_a_running_device_back_from_an_outage_connects_first(self):
        device = self.start()
        self.gateway.sessions[-1].fail = True
        self.clock.seconds += 5 * DAY_S
        device.poll()
        self.assertEqual(self.gateway.requests, [])
        self.assertEqual(self.passwords(), ["qm_dsk_0", "qm_dsk_0"])
        self.assertTrue(device._renew_after < self.clock() + RENEW_SPREAD_S)

    def test_never_spreads_past_two_thirds_of_the_lifetime(self):
        self.clock.seconds += 20 * DAY_S - 60
        device = self.start()
        self.assertTrue(device._renew_after <= T0 + 20 * DAY_S)

    def test_a_failed_renewal_waits_15_minutes(self):
        device = self.start()
        self.gateway.renews = False
        self.clock.seconds += DAY_S + RENEW_SPREAD_S
        for _ in range(30):
            device.renew_if_due()
            self.clock.seconds += 60
        self.assertEqual(len(self.gateway.requests), 2)
        self.assertIsNotNone(device.renew_error)

    def test_never_uses_a_renewed_credential_the_store_damaged(self):
        for damage in (lambda _: None, lambda saved: dict(saved, token="qm_"), self.unreadable):
            self.setUp()
            store = DamagingStore(self.store.credential, damage)
            device = self.start(store)
            self.clock.seconds += DAY_S + RENEW_SPREAD_S
            self.assertFalse(device.renew_if_due())
            device.publish_reading({"temperature": 1})
            self.assertEqual(self.passwords(), ["qm_dsk_0"])
            self.assertIn("did not keep the renewed credential", str(device.renew_error))
            assert store.credential is not None
            self.assertEqual(store.credential["token"], "qm_dsk_0")

    def unreadable(self, _):
        raise CredentialError("the stored credential is not JSON")

    def renewed(self, refusals):
        """A device that has just renewed, the gateway refusing its next `refusals` sessions."""
        device = self.start()
        self.clock.seconds += DAY_S + RENEW_SPREAD_S
        self.gateway.limit_refusals = refusals
        self.assertTrue(device.renew_if_due())
        self.assertEqual(self.stored_token(), "qm_dsk_1")
        return device

    def test_gets_back_in_with_the_old_credential_when_the_new_one_is_refused(self):
        device = self.renewed(refusals=1)
        self.loop(device, 600, step=60)
        self.assertEqual(self.passwords(), ["qm_dsk_0", "qm_dsk_0"])
        self.assertEqual(self.stored_readings(), 10)
        self.assertEqual(self.stored_token(), "qm_dsk_0")
        # And it renews again later.
        self.loop(device, 900, step=60)
        self.assertEqual(self.passwords()[-1], "qm_dsk_2")
        self.assertEqual(self.stored_token(), "qm_dsk_2")

    def test_returns_to_the_new_credential_when_the_old_one_is_refused_too(self):
        device = self.renewed(refusals=2)
        self.loop(device, 1200, step=60)
        self.assertEqual(self.passwords(), ["qm_dsk_0", "qm_dsk_1"])
        self.assertEqual(self.stored_token(), "qm_dsk_1")
        self.assertEqual(self.stored_readings(), 20)

    def test_keeps_the_new_credential_when_its_first_link_drops(self):
        device = self.renewed(refusals=0)
        self.gateway.sessions[-1].fail = True
        self.gateway.refusals = 2
        self.loop(device, 600, step=60)
        self.assertEqual(self.passwords(), ["qm_dsk_0", "qm_dsk_1", "qm_dsk_1"])

    def test_goes_back_to_the_new_credential_once_the_old_one_expires(self):
        device = self.renewed(refusals=1)
        device.credential.expires_at = format_iso(self.clock())
        self.clock.seconds += 600
        device.poll()
        self.assertEqual(self.passwords(), ["qm_dsk_0", "qm_dsk_1"])

    def test_a_start_whose_renewed_credential_is_refused_uses_the_old_one(self):
        self.clock.seconds += 25 * DAY_S
        self.gateway.limit_refusals = 1
        device = self.start()
        self.assertEqual(self.passwords(), ["qm_dsk_0"])
        self.assertEqual(self.stored_token(), "qm_dsk_0")
        self.assertFalse(device.renew_if_due())
        self.clock.seconds += 900
        self.assertTrue(device.renew_if_due())
        self.assertEqual(self.passwords()[-1], "qm_dsk_2")

    def test_a_start_that_refuses_both_keeps_the_renewed_one_stored(self):
        self.clock.seconds += 25 * DAY_S
        self.gateway.limit_refusals = 2
        with self.assertRaises(GatewayRefusedError):
            self.start()
        self.assertEqual(self.stored_token(), "qm_dsk_1")


class DamagingStore(MemoryStore):
    """A store that damages every credential but the first when it is read back."""

    def __init__(self, credential, damage):
        super().__init__(credential)
        self.first = credential["token"]
        self.damage = damage

    def load(self):
        saved = self.credential
        if saved is None or saved["token"] == self.first:
            return saved
        return self.damage(saved)


class OfflineCase(unittest.TestCase):
    """Starts a device on a gateway a test takes away and brings back."""

    def setUp(self):
        self.clock = Clock(T0)
        self.gateway = Gateway(self.clock)
        self.gateway.expiry["qm_dsk_0"] = T0 + 86400
        self.device = self.started()

    def started(self, **options):
        stored = credential()
        stored["expiresAt"] = format_iso(T0 + 86400)
        device = connect(
            URL,
            self.gateway,
            MemoryStore(stored),
            capabilities=[TEMPERATURE, POWER],
            broker_host="gw",
            now=self.clock,
            **options,
        )
        device._sleep_ms = self.never_sleep
        return device

    def never_sleep(self, ms):
        raise AssertionError("an offline call waited")

    def go_offline(self):
        self.gateway.sessions[-1].fail = True
        self.gateway.refusals = 1000

    def come_back(self):
        """Let the gateway accept sessions again, once any backoff has run out."""
        self.gateway.refusals = 0
        self.clock.seconds += 60

    def read(self, count, start=0):
        for value in range(start, start + count):
            self.device.publish_reading({"temperature": value}, ts_ms=value)

    def sent(self, session=None):
        """Each telemetry publish of a session, as the list of its readings' values."""
        session = self.gateway.sessions[-1] if session is None else session
        batches = []
        for topic, payload in session.published:
            if topic == "telemetry":
                body = json.loads(payload.decode())
                batches.append(
                    [reading["metrics"]["temperature"] for reading in body.get("readings", [body])]
                )
        return batches

    def out_of_memory(self, failing, times):
        """Make opened sessions run out of memory on their next `times` publishes to `failing`."""
        left = [times]
        publish = GatewaySession.publish

        def fail(self, topic, payload, msg_id=None):
            if topic == failing and left[0]:
                left[0] -= 1
                raise MemoryError
            publish(self, topic, payload, msg_id)

        GatewaySession.publish = fail
        return publish


class OfflineTest(OfflineCase):
    """A device that keeps its readings while the gateway is out of reach."""

    def test_sends_offline_readings_as_batches_before_new_ones(self):
        self.device = self.started(buffer_bytes=20000)
        self.device.subscribe("command/#")
        self.go_offline()
        self.read(130)
        self.come_back()
        self.read(1, start=130)
        batches = self.sent()
        self.assertEqual([value for batch in batches for value in batch], list(range(131)))
        self.assertTrue(all(len(batch) <= 100 for batch in batches))
        self.assertTrue(len(batches) < 8)
        self.assertEqual(batches[-1], [130])
        fresh = self.gateway.sessions[-1]
        self.assertEqual(fresh.published[0][0], "capabilities")
        self.assertEqual(fresh.subscribed, ["command/#"])
        # Nothing is sent twice.
        self.read(1, start=131)
        self.assertEqual(self.sent()[-1], [131])
        self.assertEqual(len(self.sent()), len(batches) + 1)

    def test_batches_hold_at_most_100_readings_and_2048_bytes(self):
        small = [b"{}"] * 150
        self.assertEqual(_batch_size(small, None), 100)
        large = [b"x" * 500] * 10
        self.assertEqual(_batch_size(large, None), 4)
        self.assertTrue(len(_batch_body(large, 4)) <= 2048)
        self.assertEqual(_batch_size(large, 1100), 2)

    def test_polling_sends_the_buffer_too(self):
        self.go_offline()
        self.read(3)
        self.assertEqual(self.device.poll(), [])
        self.come_back()
        self.device.poll()
        # The first was being sent when the link failed, so it goes again on its own.
        self.assertEqual(self.sent(), [[0], [1, 2]])

    def test_a_full_buffer_drops_the_oldest_readings(self):
        size = len(json.dumps({"ts": 10, "metrics": {"temperature": 10}}))
        size += READING_OVERHEAD_BYTES
        self.device = self.started(buffer_bytes=size * 5)
        self.go_offline()
        self.read(20, start=10)
        self.assertTrue(self.device._buffered <= size * 5)
        self.come_back()
        self.device.poll()
        # The first may have been stored when the link failed, so it keeps its place.
        self.assertEqual(self.sent(), [[10], [26, 27, 28, 29]])

    def test_a_reading_larger_than_the_buffer_leaves_the_rest(self):
        self.device = self.started(buffer_bytes=100)
        self.go_offline()
        self.read(1)
        self.device.publish_reading({"a_metric_name_%d" % i: i for i in range(10)})
        self.come_back()
        self.device.poll()
        self.assertEqual(self.sent(), [[0]])

    def test_keeps_a_batch_whose_publish_fails_for_the_next_session(self):
        self.go_offline()
        self.read(3)
        self.come_back()
        self.gateway.flaky = True
        self.read(1, start=3)
        self.assertEqual(len(self.gateway.sessions), 2)
        self.gateway.flaky = False
        self.clock.seconds += 60
        self.read(1, start=4)
        self.assertEqual(self.sent(), [[0], [1, 2, 3], [4]])

    def test_tries_once_per_call_and_only_when_the_backoff_is_due(self):
        self.go_offline()
        self.read(5)
        self.assertEqual(self.device.poll(), [])
        self.assertEqual(self.gateway.refusals, 999)
        self.clock.seconds += 1
        self.read(5)
        self.assertEqual(self.gateway.refusals, 998)

    def test_a_clock_set_back_does_not_hold_the_device_offline(self):
        self.go_offline()
        self.read(1)
        self.gateway.refusals = 0
        self.clock.seconds -= 3600
        self.read(1, start=1)
        self.assertEqual(self.sent(), [[0], [1]])

    def test_backs_off_from_a_gateway_that_accepts_then_drops_the_device(self):
        self.gateway.flaky = True
        self.gateway.sessions[-1].fail = True
        for _ in range(5):
            self.assertEqual(self.device.poll(), [])
        self.assertEqual(len(self.gateway.sessions), 2)

    def test_backs_off_from_a_session_that_only_drops_when_polled(self):
        self.gateway.sessions[-1].fail = True
        for _ in range(300):
            self.device.publish_reading({"temperature": 1})
            self.gateway.sessions[-1].fail = True
            self.device.poll()
            self.clock.seconds += 1
        self.assertTrue(len(self.gateway.sessions) < 60)

    def test_a_session_that_held_reconnects_at_once(self):
        self.gateway.sessions[-1].fail = True
        self.device.poll()
        self.clock.seconds += 60
        self.device.poll()
        self.gateway.sessions[-1].fail = True
        self.device.poll()
        self.assertEqual(len(self.gateway.sessions), 3)
        self.assertEqual(self.device._failures, 0)

    def test_running_out_of_memory_drops_the_oldest_half_and_tries_again(self):
        for topic in ("telemetry", "capabilities"):
            self.setUp()
            self.go_offline()
            self.read(4)
            self.come_back()
            publish = self.out_of_memory(topic, 1)
            try:
                self.read(1, start=4)
                self.assertTrue(self.gateway.sessions[-1].closed)
                self.clock.seconds += 60
                self.read(1, start=5)
            finally:
                GatewaySession.publish = publish
            self.assertEqual(self.sent(), [[2, 3, 4], [5]])
            self.assertEqual(self.gateway.sessions[-1].published[0][0], "capabilities")

    def test_running_out_of_memory_with_nothing_kept_raises(self):
        self.go_offline()
        self.device.poll()
        self.come_back()
        publish = self.out_of_memory("capabilities", 1)
        try:
            with self.assertRaises(MemoryError):
                self.device.poll()
            self.assertEqual(self.device.poll(), [])
        finally:
            GatewaySession.publish = publish
        self.assertTrue(self.gateway.sessions[-1].closed)

    def test_paces_a_long_flush_under_the_publish_budget(self):
        self.device = self.started(buffer_bytes=1000000)
        waits = []
        self.device._sleep_ms = waits.append
        self.go_offline()
        self.read(3000)
        self.come_back()
        self.device.poll()
        batches = self.sent()
        self.assertEqual(sum(len(batch) for batch in batches), 3000)
        self.assertEqual(waits, [50] * (len(batches) - 40))
        self.assertTrue(waits)

    def test_renews_only_as_often_as_it_reconnects_while_offline(self):
        self.gateway.renews = False
        self.go_offline()
        self.clock.seconds += 86400 * 3 // 4
        for _ in range(20):
            self.device.publish_reading({"temperature": 1})
            self.device.poll()
            self.device.renew_if_due()
        self.assertEqual(len(self.gateway.requests), 1)

    def test_a_renewal_that_cannot_be_stored_waits_15_minutes(self):
        self.clock.seconds += 900
        self.gateway.lifetime_s = 86400
        self.gateway.unavailable_hosts = {"gw"}
        self.gateway.sessions[-1].fail = True

        def full(credential):
            raise OSError("no space left")

        self.device._store.save = full
        with self.assertRaises(OSError):
            self.device.poll()
        for _ in range(14):
            self.clock.seconds += 60
            self.device.poll()
        self.assertEqual(len(self.gateway.requests), 1)

    def test_waits_out_a_refusal_without_blocking(self):
        self.gateway.sessions[-1].fail = True
        self.gateway.limit_refusals = 1
        self.read(1)
        self.assertIsInstance(self.device.refusal, GatewayRefusedError)
        self.clock.seconds += REFUSED_FLOOR_MS // 1000 - 1
        self.read(1, start=1)
        self.assertEqual(len(self.gateway.sessions), 1)
        self.clock.seconds += REFUSED_FLOOR_MS // 1000 + 1
        self.read(1, start=2)
        self.assertIsNone(self.device.refusal)
        self.assertEqual(self.sent(), [[0], [1], [2]])

    def test_other_publishes_and_subscribes_say_the_device_is_offline(self):
        self.go_offline()
        for _ in range(2):
            with self.assertRaises(GatewayError):
                self.device.publish("command/power", b"{}")
            with self.assertRaises(GatewayError):
                self.device.subscribe("command/#")
        self.come_back()
        self.device.poll()
        self.assertEqual(self.sent(), [])

    def test_checks_a_reading_before_keeping_it(self):
        self.gateway.max_packet_size = 200
        self.device = self.started()
        self.go_offline()
        with self.assertRaises(PayloadTooLargeError):
            self.device.publish_reading({"a_metric_name_%d" % i: i for i in range(10)})
        self.read(1)
        self.come_back()
        self.device.poll()
        self.assertEqual(self.sent(), [[0]])

    def test_drops_a_kept_reading_the_new_gateway_would_refuse(self):
        self.go_offline()
        self.device.publish_reading({"a_metric_name_%d" % i: i for i in range(10)})
        self.read(1)
        self.gateway.max_packet_size = 200
        self.come_back()
        self.device.poll()
        self.assertEqual(self.sent(), [[0]])

    def test_a_renewal_while_offline_does_not_block(self):
        self.go_offline()
        self.read(1)
        self.clock.seconds += 86400 * 2 // 3
        self.assertTrue(self.device.renew_if_due())
        self.come_back()
        self.device.poll()
        self.assertEqual(self.sent(), [[0]])

    def test_an_expired_credential_keeps_readings_and_asks(self):
        self.gateway.renews = False
        self.go_offline()
        self.read(1)
        self.clock.seconds += 86400
        self.gateway.refusals = 0
        self.gateway.checks = {URL: [{"status": "waiting", "secret": "qm_ret_1"}] * 9}
        for _ in range(4):
            self.clock.seconds += 300
            self.read(1)
        self.assertIn("on its team to allow it", str(self.device.refusal))
        self.assertEqual(self.device.credential.return_secret, "qm_ret_1")
        self.assertEqual(len(self.device._buffer), 5)


MONTH_USED = (0x97, "team's monthly events used")


class RefusedReadingTest(OfflineCase):
    """What a device does with readings the gateway answers with a failure."""

    def ids(self):
        """The `msg-id` and values of every reading publish, over all sessions."""
        found = []
        for session in self.gateway.sessions:
            for msg_id, payload in session.named:
                body = json.loads(payload.decode())
                values = [r["metrics"]["temperature"] for r in body.get("readings", [body])]
                found.append((msg_id, values))
        return found

    def refused(self):
        """The code and reason of the last refusal the device keeps."""
        refusal = self.device.reading_refusal
        return None if refusal is None else (refusal.code, refusal.reason)

    def test_names_every_reading_apart(self):
        self.read(3)

        ids = [msg_id for msg_id, _ in self.ids()]
        self.assertEqual(len(set(ids)), 3)

    def test_a_batch_sent_again_keeps_its_id(self):
        self.go_offline()
        self.device.poll()
        self.read(3)
        self.come_back()
        self.gateway.unanswered = 1
        self.device.poll()
        self.read(1, start=3)
        self.clock.seconds += 60
        self.device.poll()

        (first, values), (second, again), (rest, newer) = self.ids()
        self.assertEqual((first, values), (second, again))
        self.assertEqual(values, [0, 1, 2])
        self.assertEqual(newer, [3])
        self.assertNotEqual(rest, first)

    def test_a_reading_sent_again_on_a_fresh_session_keeps_its_id(self):
        self.gateway.unanswered = 1
        self.read(1)

        (first, _), (second, _) = self.ids()
        self.assertEqual(first, second)
        self.assertEqual(self.sent(), [[0]])

    def test_a_reading_kept_after_no_answer_keeps_its_id(self):
        self.gateway.unanswered = 1
        self.gateway.refusals = 1
        self.read(2)
        self.clock.seconds += 60
        self.device.poll()

        ids = self.ids()
        self.assertEqual([values for _, values in ids], [[0], [0], [1]])
        self.assertEqual(ids[0][0], ids[1][0])

    def test_sends_a_reading_refused_for_now_again_after_a_wait(self):
        for refusal in (
            (0x83, "broker busy"),
            (0x97, "quota exceeded"),
            (0x97, "team's ingest rate exceeded"),
            (0x97, ""),
        ):
            self.setUp()
            session = self.gateway.sessions[-1]
            session.refusals = [refusal]
            self.read(2)
            self.device.poll()
            self.assertEqual(self.sent(), [])
            self.assertEqual(self.refused(), refusal)
            self.clock.seconds += 60
            self.device.poll()

            self.assertEqual(self.sent(), [[0], [1]])
            ids = self.ids()
            self.assertEqual(ids[0], ids[1])
            self.assertIsNone(self.device.reading_refusal)
            self.assertEqual(self.gateway.sessions, [session])

    def test_waits_longer_each_time_it_is_refused(self):
        session = self.gateway.sessions[-1]
        session.refusals = [(0x83, "broker busy")] * 4
        self.read(1)
        for held in (1, 2, 3, 4):
            self.assertEqual(self.device._held, held)
            self.assertTrue(100 <= self.device._held_ms <= 1000 * 2 ** (held - 1))
            self.device.poll()
            self.assertEqual(len(session.named), held)
            self.clock.seconds += 60
            self.device.poll()

        self.assertEqual(self.sent(), [[0]])
        self.assertEqual(self.device._held, 0)

    def test_drops_a_batch_refused_for_good_and_sends_the_rest(self):
        self.go_offline()
        self.device.poll()
        for value in range(6):
            self.device.publish_reading({"m%d" % i: value for i in range(40)}, ts_ms=value)
        self.come_back()
        self.gateway.answers = [(0x99, "invalid metric name")]
        self.device.poll()

        named = self.gateway.sessions[-1].named
        self.assertTrue(len(named) > 1)
        published = [
            body for topic, body in self.gateway.sessions[-1].published if topic != "capabilities"
        ]
        self.assertEqual(published, [body for _, body in named[1:]])
        self.assertEqual(self.device._buffer, [])

    def test_drops_a_reading_refused_for_good(self):
        session = self.gateway.sessions[-1]
        session.refusals = [(0x99, "too many metrics")]
        self.read(1)
        self.assertEqual(self.refused(), (0x99, "too many metrics"))
        self.read(1, start=1)

        self.assertEqual(self.sent(), [[1]])
        self.assertIsNone(self.device.reading_refusal)

    def offline(self, count, buffer_bytes=8192):
        """Keep `count` readings while offline, and bring the gateway back."""
        self.device = self.started(buffer_bytes=buffer_bytes)
        self.go_offline()
        self.device.poll()
        self.read(count)
        self.come_back()

    def test_a_batch_refused_for_now_keeps_its_id(self):
        self.offline(3)
        self.gateway.answers = [(0x97, "quota exceeded")]
        self.device.poll()
        self.read(1, start=3)
        self.clock.seconds += 60
        self.device.poll()

        first, again, rest = self.ids()
        self.assertEqual(first, again)
        self.assertEqual((first[1], rest[1]), ([0, 1, 2], [3]))

    def test_a_clock_set_back_does_not_hold_a_refused_reading(self):
        self.gateway.sessions[-1].refusals = [(0x83, "broker busy")]
        self.read(1)
        self.clock.seconds -= 3600
        self.device.poll()

        self.assertEqual(self.sent(), [[0]])

    def test_a_new_session_does_not_cut_a_wait_short(self):
        self.gateway.sessions[-1].refusals = [(0x97, "quota exceeded")]
        self.read(1)
        self.device._held_ms = 20000
        self.gateway.sessions[-1].fail = True
        self.device.poll()
        self.assertEqual(len(self.gateway.sessions), 2)
        self.assertEqual(self.sent(), [])
        self.clock.seconds += 21
        self.device.poll()

        self.assertEqual(self.sent(), [[0]])

    def test_a_refusal_for_good_ends_the_wait_before_it(self):
        self.gateway.sessions[-1].refusals = [(0x83, "broker busy"), (0x99, "too many metrics")]
        self.read(1)
        self.clock.seconds += 60
        self.device.poll()

        self.assertEqual((self.device._held, self.device._buffer), (0, []))

    def one_reading(self):
        """The buffer bytes that hold exactly one of `read`'s readings."""
        size = len(json.dumps({"ts": 0, "metrics": {"temperature": 0}}))
        return size + READING_OVERHEAD_BYTES

    def test_sends_a_due_reading_before_a_full_buffer_would_drop_it(self):
        self.device = self.started(buffer_bytes=self.one_reading())
        self.gateway.sessions[-1].refusals = [(0x83, "broker busy")]
        self.read(1)
        self.clock.seconds += 60
        self.read(1, start=1)

        self.assertEqual(self.sent(), [[0], [1]])

    def test_a_full_buffer_never_splits_a_batch_that_may_be_stored(self):
        self.offline(3, buffer_bytes=self.one_reading() * 4)
        self.gateway.unanswered = 1
        self.device.poll()
        self.read(3, start=3)
        self.clock.seconds += 60
        self.device.poll()

        first, again, rest = self.ids()
        self.assertEqual(first, again)
        self.assertEqual((first[1], rest[1]), ([0, 1, 2], [5]))

    def test_a_full_buffer_drops_the_whole_batch_when_nothing_follows_it(self):
        self.offline(3, buffer_bytes=self.one_reading() * 3)
        self.gateway.unanswered = 1
        self.device.poll()
        self.read(1, start=3)
        self.clock.seconds += 60
        self.device.poll()

        self.assertEqual([values for _, values in self.ids()], [[0, 1, 2], [3]])
        self.assertEqual(self.device._buffered, 0)

    def test_a_full_buffer_drops_one_reading_of_a_batch_known_not_stored(self):
        self.offline(3, buffer_bytes=self.one_reading() * 3)
        self.gateway.answers = [(0x97, "quota exceeded")]
        self.device.poll()
        self.read(1, start=3)
        self.clock.seconds += 60
        self.device.poll()

        first, rest = self.ids()
        self.assertEqual((first[1], rest[1]), ([0, 1, 2], [1, 2, 3]))
        self.assertNotEqual(first[0], rest[0])

    def test_a_busy_gateway_may_have_stored_a_batch(self):
        self.offline(3, buffer_bytes=self.one_reading() * 3)
        self.gateway.answers = [(0x83, "broker busy")]
        self.device.poll()
        self.read(1, start=3)
        self.clock.seconds += 60
        self.device.poll()

        self.assertEqual([values for _, values in self.ids()], [[0, 1, 2], [3]])

    def test_running_out_of_memory_keeps_the_newer_half_of_one_batch(self):
        self.offline(20)
        publish = self.out_of_memory("telemetry", 1)
        try:
            self.device.poll()
            self.clock.seconds += 60
            self.device.poll()
        finally:
            GatewaySession.publish = publish

        self.assertEqual(self.sent(), [list(range(10, 20))])

    def test_backs_off_when_closing_runs_out_of_memory_too(self):
        session = self.gateway.sessions[-1]
        session.refusals = [(0x83, "broker busy")]
        self.read(4)
        self.clock.seconds += 60

        def fail():
            raise MemoryError

        session.close = fail
        publish = self.out_of_memory("telemetry", 1)
        try:
            self.assertEqual(self.device.poll(), [])
        finally:
            GatewaySession.publish = publish

        self.assertEqual((self.device._failures, len(self.device._buffer)), (1, 2))

    def test_an_unanswered_reading_too_large_to_keep_is_dropped(self):
        self.device = self.started(buffer_bytes=self.one_reading())
        self.gateway.sessions[-1].refusals = [(0x83, "broker busy")]
        self.device.publish_reading({"a_longer_metric_name": 1}, ts_ms=0)
        self.assertEqual((self.device._buffer, self.device._batch), ([], None))
        self.read(1)

        self.assertEqual(self.sent(), [[0]])

    def test_running_out_of_memory_on_a_live_session_keeps_commands_and_recovers(self):
        handled = []
        self.device.on_command("power", handled.append)
        session = self.gateway.sessions[-1]
        session.refusals = [(0x83, "broker busy")]
        self.read(4)
        session.inbound = [("command/power", b'{"value": true}')]
        self.clock.seconds += 60
        publish = self.out_of_memory("telemetry", 1)
        try:
            self.assertEqual(self.device.poll(), [])
            self.assertEqual(handled, [True])
            self.assertTrue(session.closed)
            self.clock.seconds += 60
            self.device.poll()
        finally:
            GatewaySession.publish = publish

        self.assertEqual(self.sent(), [[2, 3]])

    def test_running_out_of_memory_on_a_new_reading_drops_the_session(self):
        session = self.gateway.sessions[-1]
        publish = self.out_of_memory("telemetry", 1)
        try:
            with self.assertRaises(MemoryError):
                self.read(1)
            self.assertTrue(session.closed)
            self.clock.seconds += 60
            self.read(1, start=1)
        finally:
            GatewaySession.publish = publish

        self.assertEqual(self.sent(), [[1]])

    def test_clears_the_buffer_once_the_month_is_used(self):
        self.go_offline()
        self.device.poll()
        for value in range(6):
            self.device.publish_reading({"m%d" % i: value for i in range(40)}, ts_ms=value)
        self.come_back()
        self.gateway.answers = [MONTH_USED]
        self.device.poll()

        self.assertEqual(len(self.gateway.sessions[-1].named), 1)
        self.assertEqual((self.device._buffer, self.device._buffered), ([], 0))
        self.assertIn("monthly events used", str(self.device.reading_refusal))

    def test_drops_a_reading_once_the_month_is_used(self):
        session = self.gateway.sessions[-1]
        session.refusals = [MONTH_USED]
        self.read(1)
        self.assertEqual(self.device._buffer, [])
        self.read(1, start=1)

        self.assertEqual(self.sent(), [[1]])

    def test_a_link_that_fails_while_sending_again_reconnects(self):
        session = self.gateway.sessions[-1]
        session.refusals = [(0x83, "broker busy")]
        self.read(1)
        self.clock.seconds += 60
        self.gateway.unanswered = 1
        self.device.poll()
        self.assertTrue(session.closed)
        self.device.poll()

        self.assertEqual(self.sent(), [[0]])
        self.assertEqual(len({self.ids()[i][0] for i in range(3)}), 1)

    def test_cuts_a_batch_again_for_a_gateway_with_a_lower_ceiling(self):
        self.go_offline()
        self.device.poll()
        self.read(4)
        self.come_back()
        self.gateway.unanswered = 1
        self.device.poll()
        self.gateway.max_packet_size = 170
        self.clock.seconds += 60
        self.device.poll()

        self.assertEqual(self.sent(), [[0, 1, 2], [3]])

    def test_without_a_buffer_a_reading_refused_for_now_raises(self):
        self.device = self.started(buffer_bytes=0)
        self.gateway.sessions[-1].refusals = [(0x83, "broker busy"), (0x99, "too many metrics")]
        with self.assertRaises(GatewayError) as caught:
            self.read(1)
        self.assertIn("broker busy", str(caught.exception))
        self.read(1)
        self.assertEqual(self.refused(), (0x99, "too many metrics"))
        self.assertEqual(self.sent(), [])


class RefusedDeviceTest(unittest.TestCase):
    """What a running device does while the gateway refuses it."""

    def setUp(self):
        self.clock = Clock(T0)
        self.gateway = Gateway(self.clock)
        self.gateway.expiry = {"qm_dsk_0": T0 + 86400}
        stored = credential()
        stored["expiresAt"] = format_iso(T0 + 86400)
        self.device = connect(
            URL,
            self.gateway,
            MemoryStore(stored),
            capabilities=[TEMPERATURE],
            broker_host="gw",
            now=self.clock,
        )
        self.gateway.limit_refusals = 1000

    def refused_for(self, minutes):
        """Take a reading a minute while the gateway refuses every session."""
        self.gateway.sessions[-1].fail = True
        for _ in range(minutes):
            self.clock.seconds += 60
            self.device.publish_reading({"temperature": 21.0})

    def asked(self):
        return [url for _, url, _, _ in self.gateway.requests]

    def test_stops_within_minutes_once_its_device_is_deleted(self):
        self.gateway.checks = {URL: 401}
        with self.assertRaises(CredentialError) as caught:
            self.refused_for(12)
        self.assertIn("deleted", str(caught.exception))
        self.assertIn("qualithm deploy", str(caught.exception))
        self.assertIsInstance(self.device.refusal, GatewayRefusedError)
        method, url, headers, _ = self.gateway.requests[0]
        self.assertEqual((method, url), ("POST", URL + RETURN))
        self.assertTrue(headers["authorization"].startswith("Basic "))

    def test_stops_when_it_is_deleted_after_a_long_refusal(self):
        self.refused_for(120)
        self.gateway.checks = {URL: 401}
        with self.assertRaises(CredentialError):
            self.refused_for(25)

    def test_keeps_trying_while_parked_and_asks_every_15_minutes(self):
        self.refused_for(240)
        self.assertTrue(8 <= len(self.asked()) <= 16)
        self.assertEqual(set(self.asked()), {URL + RETURN})
        at = self.gateway.requested_at
        self.assertTrue(all(at[i + 1] - at[i] >= 900 for i in range(len(at) - 1)))
        self.gateway.limit_refusals = 0
        self.clock.seconds += 300
        self.device.poll()
        self.assertIsNone(self.device.refusal)

    def test_does_not_ask_about_one_refusal(self):
        self.gateway.checks = {URL: 401}
        self.gateway.limit_refusals = 1
        self.refused_for(10)
        self.assertEqual(self.asked(), [])
        self.assertIsNone(self.device.refusal)

    def test_only_a_401_stops_it(self):
        for answer in (400, 403, 404, 429, 500, 503, OSError("unreachable"), MemoryError()):
            self.setUp()
            self.gateway.checks = {URL: answer}
            self.refused_for(60)
            self.assertTrue(len(self.asked()) >= 2, repr(answer))

    def test_asks_the_provisioning_url_before_believing_a_zone(self):
        self.device.credential.api_url = ZONE_API
        self.gateway.checks = {ZONE_API: 401}
        self.refused_for(12)
        self.assertEqual(self.asked(), [ZONE_API + RETURN, URL + RETURN])
        self.gateway.checks = {ZONE_API: 401, URL: 401}
        with self.assertRaises(CredentialError):
            self.refused_for(25)

    def test_never_asks_about_a_certificate_it_cannot_sign_for(self):
        self.device.credential.kind = "cert"
        self.gateway.checks = {URL: 401}
        self.refused_for(60)
        self.assertEqual(self.asked(), [])


WAITING = {"status": "waiting", "askAgainSeconds": 60}
ASKED = {"status": "waiting", "askAgainSeconds": 60, "secret": "qm_ret_1"}


def approved(secret):
    """The answer that lets a device back in with `secret`."""
    issued = {"secret": secret, "credential": {"expiresAt": format_iso(T0 + 90 * DAY_S)}}
    return {"status": "approved", "issued": issued}


class LossyStore(MemoryStore):
    """A store that doesn't keep one credential."""

    def save(self, credential):
        if credential["token"] != "qm_dsk_lost":
            super().save(credential)


class FullStore(MemoryStore):
    """A store whose first two saves fail."""

    refused = 0

    def save(self, credential):
        if self.refused < 2:
            self.refused += 1
            raise OSError("no space left")
        super().save(credential)


class ComingBackTest(unittest.TestCase):
    """What a device does once its credential has expired or been replaced."""

    def setUp(self):
        self.clock = Clock(T0 + 40 * DAY_S)
        self.gateway = Gateway(self.clock)
        self.gateway.renews = False
        self.gateway.expiry = {"qm_dsk_0": T0 + 30 * DAY_S, "qm_dsk_new": T0 + 90 * DAY_S}
        stored = credential()
        stored["expiresAt"] = format_iso(T0 + 30 * DAY_S)
        self.store = MemoryStore(stored)

    def start(self):
        """Connect as a board does, retrying refusals for 20 tries."""
        refused = refused_check(self.gateway, self.store, URL, self.clock)
        for _ in range(20):
            try:
                return connect(
                    URL,
                    self.gateway,
                    self.store,
                    capabilities=[TEMPERATURE],
                    broker_host="gw",
                    now=self.clock,
                )
            except GatewayRefusedError:
                if refused() != 0:
                    self.clock.seconds += 61
        raise DoneWatchingError

    def stored(self):
        return self.store.load() or {}

    def bodies(self):
        return [
            json.loads(body.decode())
            for _, url, _, body in self.gateway.requests
            if url.endswith(RETURN)
        ]

    def test_asks_restarts_and_comes_back_with_the_same_secret(self):
        self.gateway.checks = {URL: [ASKED, KeyboardInterrupt()]}
        with self.assertRaises(KeyboardInterrupt):
            self.start()
        self.assertEqual(self.stored()["returnSecret"], "qm_ret_1")

        self.gateway.checks = {URL: [WAITING, approved("qm_dsk_new")]}
        self.start()
        secret = {"secret": "qm_ret_1"}
        self.assertEqual(self.bodies(), [{}, secret, secret, secret])
        stored = self.stored()
        self.assertEqual(stored["token"], "qm_dsk_new")
        self.assertFalse("returnSecret" in stored)
        self.assertFalse("endedCredential" in stored)

    def test_a_replaced_credential_asks_too(self):
        self.clock.seconds = T0 + 3600
        self.gateway.limit_refusals = 4
        self.gateway.checks = {URL: [ASKED, WAITING, approved("qm_dsk_new")]}
        self.start()
        self.assertEqual(self.stored()["token"], "qm_dsk_new")

    def test_goes_back_to_its_request_when_the_approval_is_taken_back(self):
        self.gateway.revoked = {"qm_dsk_taken"}
        answers = [ASKED, approved("qm_dsk_taken"), 401, WAITING, approved("qm_dsk_new")]
        self.gateway.checks = {URL: answers}
        self.start()
        self.assertEqual(answers, [])
        self.assertEqual(self.stored()["token"], "qm_dsk_new")
        self.assertEqual(self.bodies()[3], {"secret": "qm_ret_1"})

    def test_stays_on_its_request_when_the_store_loses_the_new_credential(self):
        self.gateway.checks = {URL: [ASKED, approved("qm_dsk_lost")] + [WAITING] * 20}
        self.store = LossyStore(self.store.load())
        with self.assertRaises(DoneWatchingError):
            self.start()
        self.assertEqual(self.stored()["returnSecret"], "qm_ret_1")

    def test_stores_its_secret_later_when_the_store_was_full(self):
        self.gateway.checks = {URL: [ASKED, WAITING, WAITING, approved("qm_dsk_new")]}
        store = self.store = FullStore(self.store.load())
        self.start()
        self.assertEqual(store.refused, 2)
        secret = {"secret": "qm_ret_1"}
        self.assertEqual(self.bodies(), [{}, secret, secret, secret])
        self.assertEqual(self.stored()["token"], "qm_dsk_new")

    def test_a_wrong_clock_alone_starts_nothing(self):
        self.gateway.expiry["qm_dsk_0"] = T0 + 90 * DAY_S
        self.start()
        self.assertEqual(self.bodies(), [])

    def test_a_running_device_comes_back_with_its_readings(self):
        self.clock.seconds = T0
        device = self.start()
        self.clock.seconds = T0 + 31 * DAY_S
        self.gateway.sessions[-1].fail = True
        self.gateway.checks = {URL: [ASKED, WAITING, approved("qm_dsk_new")]}
        for _ in range(12):
            device.publish_reading({"temperature": 21.0})
            self.clock.seconds += 300
        self.assertEqual(device.credential.token, "qm_dsk_new")
        self.assertIsNone(device.refusal)
        self.assertEqual(device._buffer, [])
        self.assertFalse("endedCredential" in self.stored())


if __name__ == "__main__":
    unittest.main()
