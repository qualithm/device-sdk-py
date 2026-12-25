"""In-memory fakes of the three interfaces, for tests on the host and the Unix port."""

import json

from qualithm_device import GatewayUnavailableError, PublishRefusedError, SessionRefusedError


def wire(name):
    """Load a wire fixture from tests/wire/."""
    with open("tests/wire/" + name + ".json") as file:
        return json.load(file)


class Response:
    """A scripted HTTP response."""

    def __init__(self, status, body=None, raw=None):
        self.status = status
        self.raw = raw if raw is not None else (b"" if body is None else json.dumps(body).encode())


class FakeSession:
    """An MQTT session that records publishes and subscriptions, and hands out queued messages."""

    def __init__(self, max_packet_size=None):
        self.max_packet_size = max_packet_size
        self.published = []
        self.subscribed = []
        self.inbound = []
        self.closed = False
        self.fail = False
        #: The (code, reason) the next named publishes are refused with, in order.
        self.refusals = []
        #: Every named publish, refused ones too: its `msg-id` and payload.
        self.named = []

    def publish(self, topic, payload, msg_id=None):
        if self.fail:
            raise OSError("link down")
        if msg_id is not None:
            self.named.append((msg_id, payload))
            if self.refusals:
                code, reason = self.refusals.pop(0)
                raise PublishRefusedError(code, reason)
        self.published.append((topic, payload))

    def subscribe(self, topic_filter):
        if self.fail:
            raise OSError("link down")
        self.subscribed.append(topic_filter)

    def poll(self):
        if self.fail:
            raise OSError("link down")
        messages = self.inbound
        self.inbound = []
        return messages

    def close(self):
        self.closed = True


class FakeTransport:
    """An HTTPS client answering by path from a script; an MQTT client opening FakeSessions."""

    def __init__(self, responses=None, max_packet_size=None):
        self.responses = responses or {}
        self.requests = []
        self.opened = []
        self.sessions = []
        self.max_packet_size = max_packet_size
        self.unreachable = False
        #: HTTPS hosts that fail as a DNS, TLS or connection failure does: with no HTTP response.
        self.unreachable_hosts = set()
        #: Answers for one host and path, ahead of `responses`.
        self.host_responses = {}
        self.refuse = False
        self.unavailable_hosts = set()
        #: Hosts that refuse the device's session.
        self.refusing_hosts = set()

    def request(self, method, url, headers, body):
        self.requests.append(
            (method, url, headers, None if body is None else json.loads(body.decode()))
        )
        after_scheme = url.split("//", 1)[-1]
        slash = after_scheme.index("/")
        host = after_scheme[:slash].split(":")[0]
        if self.unreachable or host in self.unreachable_hosts:
            raise OSError("ECONNREFUSED")
        path = after_scheme[slash:]
        response = self.host_responses.get((host, path)) or self.responses[path]
        return response.status, response.raw

    def open(self, host, port, client_id, username, password, key_pem, cert_pem, keepalive_s):  # noqa: PLR0917
        if self.refuse:
            raise OSError("connection refused")
        if host in self.unavailable_hosts:
            self.opened.append({"host": host, "port": port, "refused": True})
            raise GatewayUnavailableError("another gateway serves the device (code 0x9d)")
        if host in self.refusing_hosts:
            raise SessionRefusedError("the gateway refused the device (code 0x87)")
        self.opened.append(
            {
                "host": host,
                "port": port,
                "client_id": client_id,
                "username": username,
                "password": password,
                "key_pem": key_pem,
                "cert_pem": cert_pem,
                "keepalive_s": keepalive_s,
            }
        )
        session = FakeSession(self.max_packet_size)
        self.sessions.append(session)
        return session


class FakeCrypto:
    """Key generation and signing that record their inputs and return predictable values."""

    def __init__(self):
        self.generated = 0
        self.signed = []

    def generate_csr(self, device_id):
        self.generated += 1
        return "key-%d" % self.generated, "csr-for-%s-%d" % (device_id, self.generated)

    def sign(self, private_key_pem, message):
        self.signed.append((private_key_pem, message))
        return b"\x01\x02signature"


class MemoryStore:
    """A credential store held in memory, recording each save."""

    def __init__(self, credential=None):
        self.credential = credential
        self.saves = []

    def load(self):
        return self.credential

    def save(self, credential):
        self.credential = credential
        self.saves.append(credential)

    def clear(self):
        self.credential = None
