"""An MQTT 5.0 session over a TLS stream, as much of the protocol as the gateway speaks."""

from qualithm_device._errors import (
    REFUSED_CAUSES,
    GatewayUnavailableError,
    PublishRefusedError,
    SessionRefusedError,
)

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from socket import socket as Socket  # noqa: N812 -- the class behind the function

    from tls import SSLSocket as Stream

_CONNACK = 2
_PUBLISH = 3
_PUBACK = 4
_SUBACK = 9
_DISCONNECT = 14

#: From here up, a reason code is a failure.
_FAILURE = 0x80
_NOT_AUTHORIZED = 0x87
_QUOTA_EXCEEDED = 0x97
#: Use another server, and server moved.
_REDIRECTS = (0x9C, 0x9D)

_SERVER_KEEP_ALIVE = 0x13
_REASON_STRING = 0x1F
_USER_PROPERTY = 0x26
_MAXIMUM_PACKET_SIZE = 0x27
#: How many bytes each fixed-size property's value takes.
_SIZES = {
    0x01: 1,
    0x17: 1,
    0x19: 1,
    0x24: 1,
    0x25: 1,
    0x28: 1,
    0x29: 1,
    0x2A: 1,
    0x13: 2,
    0x21: 2,
    0x22: 2,
    0x23: 2,
    0x02: 4,
    0x11: 4,
    0x18: 4,
    0x27: 4,
}
#: The properties whose value carries its own length.
_TEXTS = (0x03, 0x08, 0x09, 0x12, 0x15, 0x16, 0x1A, 0x1C, 0x1F)

#: The user property that names a command.
_COMMAND_ID = b"command-id"
#: How many commands a device remembers: more than the platform has in retry for one device.
_COMMANDS_KEPT = 16

_MAX_PACKET_ID = 65535
_MAX_KEEP_ALIVE_S = 65535


def read_exact(stream: "Stream", size: int) -> bytes:
    """Read exactly `size` bytes.

    Args:
        stream: The stream.
        size: How many bytes.

    Returns:
        The bytes.

    Raises:
        OSError: The connection closed, or nothing arrived in time.
    """
    data = b""
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            raise OSError("the connection closed or timed out mid-read")
        data += chunk
    return data


def _varint(value: int) -> bytes:
    """A variable byte integer."""
    encoded = bytearray()
    while value > 0x7F:  # noqa: PLR2004 -- seven bits a byte
        encoded.append(value & 0x7F | 0x80)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def _text(value: "bytes | str") -> bytes:
    """A string or binary field: its length, then its bytes."""
    data = value.encode() if isinstance(value, str) else value
    return len(data).to_bytes(2, "big") + data


def _uint(data: bytes, at: int, size: int) -> int:
    """The big-endian integer at `at`."""
    if at + size > len(data):
        raise IndexError("the packet ends early")
    return int.from_bytes(data[at : at + size], "big")


def _properties(data: bytes, at: int) -> "tuple[dict[int, int | bytes], int]":
    """The property block at `at`, with a command's id as its only user property, and its end."""
    found: dict[int, int | bytes] = {}
    size = shift = 0
    while True:
        byte = data[at]
        at += 1
        size |= (byte & 0x7F) << shift
        shift += 7
        if byte < 0x80:  # noqa: PLR2004 -- the last byte has no continuation bit
            break
    end = at + size
    while at < end:
        key = data[at]
        at += 1
        if key == _USER_PROPERTY:
            name = at + 2
            at = name + _uint(data, at, 2)
            value = at + 2
            if data[name:at] == _COMMAND_ID:
                found[key] = data[value : value + _uint(data, at, 2)]
            at = value + _uint(data, at, 2)
        elif key in _TEXTS:
            size = _uint(data, at, 2)
            found[key] = data[at + 2 : at + 2 + size]
            at += 2 + size
        elif key in _SIZES:
            found[key] = _uint(data, at, _SIZES[key])
            at += _SIZES[key]
        else:
            raise ValueError("an unknown property")
    if at != end or end > len(data):
        raise IndexError("the properties overrun")
    return found, end


def _reason_string(data: bytes, at: int) -> str:
    """The reason string the properties at `at` carry, or an empty string."""
    detail = _properties(data, at)[0].get(_REASON_STRING) if at < len(data) else None
    return detail.decode() if isinstance(detail, bytes) else ""


def _reason(code: int, data: bytes, at: int) -> str:
    """A reason code, and the reason string when the properties at `at` carry one."""
    detail = _reason_string(data, at)
    return "code 0x%02x%s" % (code, detail and ": " + detail)


def _refusal(code: int, reason: str) -> OSError:
    """The error for a CONNACK that refuses the session."""
    if code in _REDIRECTS:
        return GatewayUnavailableError(f"another gateway serves the device ({reason})")
    if code == _NOT_AUTHORIZED:
        return SessionRefusedError(
            f"the gateway refused the device ({reason}) because {REFUSED_CAUSES}"
        )
    if code == _QUOTA_EXCEEDED:
        return SessionRefusedError(f"the gateway refused the device ({reason})")
    return OSError(f"the gateway refused the session ({reason})")


class Session:
    """An MQTT 5.0 session. Made by `Transport.open`.

    Attributes:
        max_packet_size: The largest payload the gateway accepts, or None when it named none.
    """

    def __init__(  # noqa: PLR0913, PLR0917 -- only `Transport.open` calls it
        self,
        stream: "Stream",
        sock: "Socket",
        timeout_s: int,
        keepalive_s: int,
        now: "Callable[[], float]",
        commands: "list[bytes]",
    ) -> None:
        """Take over a TLS stream; use `Transport.open` rather than calling this.

        Args:
            stream: The TLS stream.
            sock: The socket under it, which sets how long a read waits.
            timeout_s: How long a read or write waits on the network.
            keepalive_s: The keep-alive interval to ask for; 0 for none.
            now: The clock, in Unix seconds.
            commands: The ids of the last commands polled, which outlives the session: the platform
                sends a command again on a new one when it saw no acknowledgement.
        """
        self.max_packet_size: int | None = None
        self._stream = stream
        self._sock = sock
        self._timeout_s = timeout_s
        self._keepalive_s = min(keepalive_s, _MAX_KEEP_ALIVE_S)
        self._now = now
        self._last_sent = now()
        self._packet_id = 0
        self._commands = commands
        #: Each message, with the packet id to acknowledge and the command id, or empty for none.
        self._inbound: list[tuple[str, bytes, bytes, bytes]] = []

    def connect(self, client_id: str, username: "str | None", password: "str | None") -> None:
        """Open the MQTT session, keeping no state from an earlier one.

        Args:
            client_id: The MQTT client id.
            username: The username, or None.
            password: The password, or None.

        Raises:
            GatewayUnavailableError: Another gateway serves the device.
            SessionRefusedError: The gateway refused the device.
            OSError: The connection failed, or the gateway refused the session.
        """
        flags = 0x02
        fields = _text(client_id)
        if username is not None:
            flags |= 0x80
            fields += _text(username)
        if password is not None:
            flags |= 0x40
            fields += _text(password)
        head = b"\x00\x04MQTT\x05" + bytes([flags]) + self._keepalive_s.to_bytes(2, "big")
        self._send(0x10, head + b"\x00" + fields)
        body = self._answer(_CONNACK)
        try:
            code = body[1]
            if code >= _FAILURE:
                raise _refusal(code, _reason(code, body, 2))
            properties, _ = _properties(body, 2)
        except (IndexError, ValueError) as err:
            raise OSError("the gateway sent a malformed packet") from err
        limit = properties.get(_MAXIMUM_PACKET_SIZE)
        if isinstance(limit, int):
            self.max_packet_size = limit
        # The gateway's own interval replaces the one asked for.
        keepalive_s = properties.get(_SERVER_KEEP_ALIVE)
        if isinstance(keepalive_s, int):
            self._keepalive_s = keepalive_s

    def publish(self, topic: str, payload: bytes, msg_id: "str | None" = None) -> None:
        """Publish at QoS 0, or with `msg_id` at QoS 1, waiting for the gateway's answer.

        Args:
            topic: The device-relative topic.
            payload: The message body.
            msg_id: Names the message, so the gateway stores one sent again with it once.

        Raises:
            PublishRefusedError: The gateway refused the message; the session stays open.
            OSError: The connection failed, or no answer came.
        """
        if msg_id is None:
            self._send(0x30, _text(topic) + b"\x00", payload)
            return
        packet_id = self._next_packet_id()
        named = bytes([_USER_PROPERTY]) + _text("msg-id") + _text(msg_id)
        self._send(0x32, _text(topic) + packet_id + _varint(len(named)) + named, payload)
        body = self._answer(_PUBACK)
        try:
            code = body[2] if len(body) > 2 else 0  # noqa: PLR2004 -- success may be left out
            reason = _reason_string(body, 3)
        except (IndexError, ValueError) as err:
            raise OSError("the gateway sent a malformed packet") from err
        if body[:2] != packet_id:
            raise OSError("the gateway acknowledged another publish")
        if code >= _FAILURE:
            raise PublishRefusedError(code, reason)

    def subscribe(self, topic_filter: str) -> None:
        """Subscribe at QoS 1 and wait for the gateway's acknowledgement.

        Args:
            topic_filter: The device-relative filter.

        Raises:
            OSError: The connection failed, or the gateway refused the subscription.
        """
        packet_id = self._next_packet_id()
        self._send(0x82, packet_id + b"\x00" + _text(topic_filter) + b"\x01")
        body = self._answer(_SUBACK)
        try:
            _, at = _properties(body, 2)
            code = body[at]
            reason = _reason(code, body, 2)
        except (IndexError, ValueError) as err:
            raise OSError("the gateway sent a malformed packet") from err
        if body[:2] != packet_id:
            raise OSError("the gateway acknowledged another subscription")
        if code >= _FAILURE:
            raise OSError(f"the gateway refused the subscription ({reason})")

    def poll(self) -> "list[tuple[str, bytes]]":
        """Ping when the keep-alive is half spent, then read every message waiting.

        A message is acknowledged only here, as it is handed over: one lost with the connection
        before that comes again. A command that comes again after it was handed over is dropped.

        Returns:
            The (topic, payload) pairs received since the last poll.

        Raises:
            OSError: The connection dropped, or the gateway ended the session.
        """
        if self._keepalive_s and self._now() - self._last_sent >= self._keepalive_s / 2:
            self._send(0xC0, b"")
        while True:
            # Only the first byte is read without waiting: once a packet starts, it all comes.
            self._sock.settimeout(0)
            try:
                first = self._stream.read(1)
            finally:
                self._sock.settimeout(self._timeout_s)
            if first is None:
                break
            if not first:
                raise OSError("the gateway closed the connection")
            self._take(first[0])
        inbound = self._inbound
        self._inbound = []
        messages: list[tuple[str, bytes]] = []
        for topic, payload, packet_id, command_id in inbound:
            if packet_id:
                try:  # noqa: SIM105 -- MicroPython has no contextlib
                    self._send(0x40, packet_id)
                except OSError:
                    # The message is here all the same; the next read finds the connection gone.
                    pass
            if command_id:
                if command_id in self._commands:
                    continue
                self._commands.append(command_id)
                del self._commands[:-_COMMANDS_KEPT]
            messages.append((topic, payload))
        return messages

    def close(self) -> None:
        """Disconnect; a connection that already dropped is closed all the same."""
        try:
            self._send(0xE0, b"")
        except OSError:
            pass
        finally:
            self.abandon()

    def abandon(self) -> None:
        """Close the connection without a goodbye, so a retry has its memory."""
        try:  # noqa: SIM105 -- MicroPython has no contextlib
            self._stream.close()
        except OSError:
            pass

    def _next_packet_id(self) -> bytes:
        """The next packet id, from 1 to 65,535. Only one is ever waiting for its answer."""
        self._packet_id = self._packet_id % _MAX_PACKET_ID + 1
        return self._packet_id.to_bytes(2, "big")

    def _send(self, first: int, head: bytes, payload: bytes = b"") -> None:
        """Send one packet: its first byte, then its body, given in two parts to save a copy."""
        for part in (bytes([first]) + _varint(len(head) + len(payload)) + head, payload):
            view = memoryview(part)
            at = 0
            while at < len(part):
                sent = self._stream.write(view[at:])
                if not sent:
                    raise OSError("the connection timed out")
                at += sent
        self._last_sent = self._now()

    def _answer(self, kind: int) -> bytes:
        """Wait for a packet of `kind` and return its body, taking the packets before it."""
        while True:
            answer = self._take(read_exact(self._stream, 1)[0], kind)
            if answer is not None:
                return answer

    def _take(self, first: int, kind: int = 0) -> "bytes | None":
        """Read the rest of a packet, and keep its message or return the body of one of `kind`.

        Raises:
            OSError: The connection failed, the gateway ended the session, or the packet is
                malformed.
        """
        size = shift = 0
        while True:
            byte = read_exact(self._stream, 1)[0]
            size |= (byte & 0x7F) << shift
            shift += 7
            if byte < 0x80:  # noqa: PLR2004 -- the last byte has no continuation bit
                break
        body = read_exact(self._stream, size)
        got = first >> 4
        if got == kind:
            return body
        try:
            if got == _PUBLISH:
                at = 2 + _uint(body, 0, 2)
                topic = body[2:at].decode()
                packet_id = b""
                if first & 0x06:
                    packet_id = body[at : at + 2]
                    at += 2
                properties, end = _properties(body, at)
                command_id = properties.get(_USER_PROPERTY)
                self._inbound.append(
                    (
                        topic,
                        body[end:],
                        packet_id,
                        command_id if isinstance(command_id, bytes) else b"",
                    )
                )
                return None
            reason = _reason(body[0], body, 1) if got == _DISCONNECT and body else ""
        except (IndexError, ValueError) as err:
            raise OSError("the gateway sent a malformed packet") from err
        if got == _DISCONNECT:
            raise OSError("the gateway ended the session" + (f" ({reason})" if reason else ""))
        return None
