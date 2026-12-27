import fake_gateway
from pico_case import PicoCase

from qualithm_device import PublishRefusedError, pico

#: Every property the protocol allows a CONNACK or a PUBLISH, by how its value is laid out.
PROPERTIES = (
    b"\x01\x01"  # payload format indicator
    b"\x11\x00\x00\x00\x0a"  # session expiry interval
    b"\x21\x04\x00"  # receive maximum
    b"\x24\x01"  # maximum QoS
    b"\x12\x00\x01a"  # assigned client identifier
    b"\x26\x00\x01k\x00\x02vv"  # user property
)


def command(command_id):
    """The properties of a command: a user property of the gateway's, then its id."""
    value = command_id.encode()
    return b"\x26\x00\x01k\x00\x01v\x26\x00\x0acommand-id\x00" + bytes([len(value)]) + value


class SessionTest(PicoCase):
    def open(self, keepalive_s=60, connack=b""):
        self.now = [0]
        fake_gateway.connack = connack
        self.transport = pico.Transport(now=lambda: self.now[0])
        session = self.transport.open("gw", 8883, "d", "d", "t", None, None, keepalive_s)
        return session, fake_gateway.connections[-1]

    def test_reads_the_largest_payload_past_every_other_property(self):
        session, _ = self.open(connack=PROPERTIES + b"\x27\x00\x02\x00\x00")

        self.assertEqual(session.max_packet_size, 131072)

    def test_publishes_and_subscribes(self):
        session, client = self.open()

        session.publish("telemetry", b"{}")
        session.publish("capabilities", b"x" * 300)
        session.subscribe("command/#")
        session.subscribe("command/power")

        self.assertEqual(client.published, [("telemetry", b"{}"), ("capabilities", b"x" * 300)])
        self.assertEqual(client.subscribed, ["command/#", "command/power"])

    def test_names_a_message_and_waits_for_its_acknowledgement(self):
        session, client = self.open()
        for answer in (b"", b"\x00", b"\x00\x00", b"\x10\x00"):
            fake_gateway.puback = answer
            session.publish("telemetry", b"x" * 300, "id-1")

        self.assertEqual(client.published, [("telemetry", b"x" * 300)] * 4)
        self.assertEqual(client.msg_ids, ["id-1"] * 4)

    def test_raises_the_gateways_refusal_and_keeps_the_session(self):
        session, client = self.open()
        for answer, reason, message in (
            (b"\x97\x08\x1f\x00\x05quota", "quota", "(code 0x97: quota)"),
            (b"\x99", "", "(code 0x99)"),
        ):
            fake_gateway.puback = answer
            with self.assertRaises(PublishRefusedError) as caught:
                session.publish("telemetry", b"{}", "id-1")
            self.assertEqual((caught.exception.code, caught.exception.reason), (answer[0], reason))
            self.assertIn(message, str(caught.exception))

        fake_gateway.puback = b""
        session.publish("telemetry", b"{}", "id-2")
        self.assertEqual(client.msg_ids[-1], "id-2")

    def test_raises_oserror_when_an_acknowledgement_is_missing_or_wrong(self):
        for answer in (
            b"",  # none
            b"\x40\x02\x00\x09",  # another publish's
            b"\x40\x04\x00\x01\x97\x05",  # properties past the end
        ):
            session, client = self.open()
            client.silent = True
            client.sock.feed(answer)
            with self.assertRaises(OSError):
                session.publish("telemetry", b"{}", "id-1")

    def test_polls_every_waiting_message(self):
        session, client = self.open()
        client.deliver("command/power", b'{"value": true}')
        client.deliver("other", b"x" * 200, PROPERTIES)

        self.assertEqual(
            session.poll(), [("command/power", b'{"value": true}'), ("other", b"x" * 200)]
        )
        self.assertEqual(session.poll(), [])
        self.assertEqual(client.sock.timeout, 10)

    def test_keeps_a_message_that_arrives_before_an_acknowledgement(self):
        session, client = self.open()
        client.deliver("command/power", b"{}")

        session.subscribe("command/+")

        self.assertEqual(session.poll(), [("command/power", b"{}")])

    def test_acknowledges_a_command_as_it_hands_it_over(self):
        session, client = self.open()
        client.deliver("command/power", b'{"value": true}', command("cmd_1"), 7)
        client.deliver("command/reboot", b"{}", b"", 8)

        self.assertEqual(client.acknowledged, [])
        self.assertEqual(
            session.poll(), [("command/power", b'{"value": true}'), ("command/reboot", b"{}")]
        )
        self.assertEqual(client.acknowledged, [7, 8])

    def test_takes_a_command_while_a_publish_waits_for_its_answer(self):
        session, client = self.open()
        # Its packet id is the one the publish is about to use, which the two sides number apart.
        client.deliver("command/power", b"{}", command("cmd_1"), 1)
        fake_gateway.puback = b"\x97"

        with self.assertRaises(PublishRefusedError):
            session.publish("telemetry", b"{}", "id-1")
        self.assertEqual(session.poll(), [("command/power", b"{}")])
        self.assertEqual(client.acknowledged, [1])

    def test_drops_a_command_that_comes_again_on_a_new_session(self):
        session, client = self.open()
        client.deliver("command/power", b"{}", command("cmd_1"), 1)
        self.assertEqual(len(session.poll()), 1)

        again = self.transport.open("gw", 8883, "d", "d", "t", None, None, 60)
        client = fake_gateway.connections[-1]
        client.deliver("command/power", b"{}", command("cmd_1"), 1)
        client.deliver("command/power", b"{}", command("cmd_2"), 2)
        self.assertEqual(again.poll(), [("command/power", b"{}")])
        self.assertEqual(client.acknowledged, [1, 2])

        # Past the ids a device remembers, the oldest is forgotten.
        for number in range(3, 19):
            client.deliver("command/power", b"{}", command("cmd_%d" % number), number)
        self.assertEqual(len(again.poll()), 16)
        client.deliver("command/power", b"{}", command("cmd_18"), 19)
        client.deliver("command/power", b"{}", command("cmd_2"), 20)
        self.assertEqual(len(again.poll()), 1)

    def test_leaves_a_command_lost_with_the_connection_unacknowledged(self):
        session, client = self.open()
        client.deliver("command/power", b"{}", command("cmd_1"), 1)
        client.sock.feed(b"\xe0\x01\x8b")  # the gateway shuts down
        with self.assertRaises(OSError):
            session.poll()
        self.assertEqual(client.acknowledged, [])

        again = self.transport.open("gw", 8883, "d", "d", "t", None, None, 60)
        fake_gateway.connections[-1].deliver("command/power", b"{}", command("cmd_1"), 1)
        self.assertEqual(again.poll(), [("command/power", b"{}")])

    def test_hands_over_a_command_it_could_not_acknowledge(self):
        session, client = self.open()
        client.deliver("command/power", b"{}", command("cmd_1"), 1)

        def fail(first, head, payload=b""):
            raise OSError(-1)

        session._send = fail
        self.assertEqual(session.poll(), [("command/power", b"{}")])

    def test_pings_once_half_the_keepalive_is_spent(self):
        session, client = self.open(keepalive_s=60)

        self.now[0] = 29
        session.poll()
        self.assertEqual(client.pings, 0)
        self.now[0] = 30
        session.poll()
        self.assertEqual(client.pings, 1)
        self.now[0] = 50
        session.publish("telemetry", b"{}")
        self.now[0] = 79
        session.poll()
        self.assertEqual(client.pings, 1)

    def test_keeps_the_interval_the_gateway_sets(self):
        session, client = self.open(keepalive_s=0, connack=b"\x13\x00\x14")

        self.now[0] = 10
        session.poll()

        self.assertEqual(client.pings, 1)

    def test_asks_for_no_more_than_the_protocols_longest_interval(self):
        _, client = self.open(keepalive_s=100000)

        self.assertEqual(client.keepalive, 65535)

    def test_never_pings_without_a_keepalive(self):
        session, client = self.open(keepalive_s=0)

        self.now[0] = 10000
        session.poll()

        self.assertEqual(client.pings, 0)

    def test_raises_oserror_when_the_link_fails(self):
        session, client = self.open()
        client.sock.fail = OSError(-1)
        for call in (
            session.poll,
            lambda: session.publish("telemetry", b"{}"),
            lambda: session.subscribe("command/#"),
        ):
            with self.assertRaises(OSError):
                call()

    def test_raises_oserror_when_the_gateway_closes_or_goes_quiet(self):
        session, client = self.open()
        client.silent = True
        with self.assertRaises(OSError):
            session.subscribe("command/#")

        client.sock.ended = True
        with self.assertRaises(OSError):
            session.poll()

    def test_raises_oserror_when_a_write_stalls(self):
        session, client = self.open()
        client.sock.write = lambda _data: None

        with self.assertRaises(OSError):
            session.publish("telemetry", b"{}")

    def test_raises_the_reason_the_gateway_ends_the_session(self):
        for body, message in (
            (b"", "the gateway ended the session"),
            (b"\x8b", "the gateway ended the session (code 0x8b)"),
            (b"\x95\x06\x1f\x00\x03big", "the gateway ended the session (code 0x95: big)"),
        ):
            session, client = self.open()
            client.sock.feed(fake_gateway.packet(0xE0, body))

            with self.assertRaises(OSError) as caught:
                session.poll()

            self.assertEqual(str(caught.exception), message)

    def test_raises_oserror_when_a_subscription_is_refused(self):
        session, _ = self.open()
        fake_gateway.suback = 0x87

        with self.assertRaises(OSError) as caught:
            session.subscribe("other/#")

        self.assertIn("code 0x87", str(caught.exception))

    def test_raises_oserror_on_a_malformed_packet(self):
        for packet in (
            b"\x30\x00",  # a message with no topic
            b"\x30\x04\x00\x01a\x09",  # properties past the end
            b"\x30\x06\x00\x01a\x02\x7f\x00",  # an unknown property
            b"\x30\x07\x00\x01a\x02\x21\x04\x00",  # a property past its block
            b"\x30\x04\x00\x01\xff\x00",  # a topic that isn't UTF-8
        ):
            session, client = self.open()
            client.sock.feed(packet)
            with self.assertRaises(OSError) as caught:
                session.poll()
            self.assertIn("malformed", str(caught.exception))

        for answer in (b"\x90\x02\x00\x01", b"\x90\x04\x00\x09\x00\x00"):
            session, client = self.open()
            client.silent = True
            client.sock.feed(answer)
            with self.assertRaises(OSError):
                session.subscribe("command/#")

        with self.assertRaises(OSError) as caught:
            self.open(connack=b"\x27\x00")
        self.assertIn("malformed", str(caught.exception))

    def test_numbers_subscriptions_from_one_again_after_the_last(self):
        session, client = self.open()
        session._packet_id = 65535

        session.subscribe("command/#")

        self.assertEqual(session._packet_id, 1)
        self.assertEqual(client.subscribed, ["command/#"])

    def test_closes_a_session_once_with_a_goodbye(self):
        session, client = self.open()

        session.close()

        self.assertTrue(client.disconnected)
        self.assertTrue(client.sock.closed)

    def test_closes_a_dropped_session_quietly(self):
        session, client = self.open()
        client.sock.fail = OSError(-1)

        def gone():
            raise OSError("EBADF")

        client.sock.close = gone

        session.close()

        self.assertFalse(client.disconnected)
