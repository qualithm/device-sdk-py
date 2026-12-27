"""A fake gateway behind `fake_socket`: it reads the MQTT 5.0 packets a session writes and answers.

Its own reader and writer, so a mistake in the SDK's encoding can't cancel itself out here.
"""

import fake_socket

PORT = 8883

connections = []
#: The CONNACK reason code the next connects are refused with, or None to accept.
refuse = None
#: The property bytes of every CONNACK.
connack = b""
#: The reason code of every SUBACK.
suback = 1
#: What follows the packet id in every PUBACK: nothing, or a reason code and its properties.
puback = b""


def packet(first, body):
    """A packet with a body under 16 KiB."""
    size = len(body)
    length = bytes([size]) if size < 128 else bytes([size & 0x7F | 0x80, size >> 7])
    return bytes([first]) + length + body


def text(value):
    return len(value).to_bytes(2, "big") + value


def properties(data):
    return bytes([len(data)]) + data


class Connection:
    """One client's connection: the CONNECT fields, and what it published and subscribed to."""

    def __init__(self, sock):
        self.sock = sock
        self.server, self.port = sock.address
        self.client_id = self.user = self.pswd = None
        self.keepalive = None
        self.clean_start = None
        self.level = None
        self.published = []
        self.subscribed = []
        self.msg_ids = []
        #: The packet id of each message the client acknowledged.
        self.acknowledged = []
        self.pings = 0
        self.disconnected = False
        #: Whether the next packets get no answer.
        self.silent = False
        self._pending = b""
        connections.append(self)

    @property
    def ssl(self):
        return self.sock.wrapped[0]

    def deliver(self, topic, payload, props=b"", packet_id=None):
        """Send the client a message, at QoS 1 when it has a packet id."""
        named = b"" if packet_id is None else packet_id.to_bytes(2, "big")
        body = text(topic.encode()) + named + properties(props) + payload
        self.sock.feed(packet(0x32 if named else 0x30, body))

    def receive(self, data):
        self._pending += data
        while len(self._pending) > 1:
            size = shift = 0
            at = 1
            while True:
                if at == len(self._pending):
                    return
                byte = self._pending[at]
                at += 1
                size |= (byte & 0x7F) << shift
                shift += 7
                if byte < 128:
                    break
            if len(self._pending) < at + size:
                return
            first, body = self._pending[0], self._pending[at : at + size]
            self._pending = self._pending[at + size :]
            answer = self._handle(first, body)
            if answer and not self.silent:
                self.sock.feed(answer)

    def _handle(self, first, body):  # noqa: PLR0911 -- one return per packet type
        if first == 0x10:
            return self._connect(body)
        if first == 0x30:
            size = int.from_bytes(body[:2], "big")
            assert body[2 + size] == 0, "a publish with properties"
            self.published.append((body[2 : 2 + size].decode(), body[3 + size :]))
            return b""
        if first == 0x32:
            size = int.from_bytes(body[:2], "big")
            at = 2 + size
            named = b"\x26\x00\x06msg-id"
            length = body[at + 2]
            assert body[at + 3 : at + 3 + len(named)] == named, "a publish at QoS 1 with no msg-id"
            value = body[at + 3 + len(named) : at + 3 + length]
            assert int.from_bytes(value[:2], "big") == len(value) - 2
            self.msg_ids.append(value[2:].decode())
            self.published.append((body[2:at].decode(), body[at + 3 + length :]))
            return packet(0x40, body[at : at + 2] + puback)
        if first == 0x40:
            assert len(body) == 2, "an acknowledgement with more than a packet id"
            self.acknowledged.append(int.from_bytes(body, "big"))
            return b""
        if first == 0x82:
            size = int.from_bytes(body[3:5], "big")
            assert body[2] == 0 and body[5 + size :] == b"\x01", "not one filter at QoS 1"
            self.subscribed.append(body[5 : 5 + size].decode())
            return packet(0x90, body[:2] + properties(b"") + bytes([suback]))
        if first == 0xC0:
            self.pings += 1
            return packet(0xD0, b"")
        assert first == 0xE0, "an unexpected packet"
        self.disconnected = True
        return b""

    def _connect(self, body):
        assert body[:6] == b"\x00\x04MQTT"
        self.level = body[6]
        flags = body[7]
        self.clean_start = bool(flags & 0x02)
        self.keepalive = int.from_bytes(body[8:10], "big")
        assert body[10] == 0, "a connect with properties"
        fields = []
        at = 11
        while at < len(body):
            size = int.from_bytes(body[at : at + 2], "big")
            fields.append(body[at + 2 : at + 2 + size].decode())
            at += 2 + size
        self.client_id = fields.pop(0)
        if flags & 0x80:
            self.user = fields.pop(0)
        if flags & 0x40:
            self.pswd = fields.pop(0)
        assert not fields, "a field no flag names"
        return packet(0x20, bytes([0, refuse or 0]) + properties(connack))


def reset():
    global refuse, connack, suback, puback  # noqa: PLW0603 -- module state a test scripts
    refuse = None
    connack = b""
    suback = 1
    puback = b""
    connections.clear()
    fake_socket.servers[PORT] = Connection
