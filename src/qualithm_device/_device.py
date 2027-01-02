"""`connect()` and the `Device` it returns: claim once, renew on time, keep one gateway session."""

import binascii
import json
import os
import time

from qualithm_device._backoff import reconnect_delay, refused_delay
from qualithm_device._capability import build_manifest, fits_declaration
from qualithm_device._credential import CERT, Broker, Credential, parse_api_url
from qualithm_device._errors import (
    CapabilityError,
    CredentialError,
    GatewayError,
    GatewayRefusedError,
    GatewayUnavailableError,
    LowMemoryError,
    PayloadTooLargeError,
    PublishRefusedError,
    RenewError,
    ReturnError,
    SessionRefusedError,
    ShortOfMemoryError,
    TooManyMetricsError,
    TopicError,
)
from qualithm_device._provision import DEFAULT_ASK_AGAIN_S, Waiting, ask_to_return, claim, renew
from qualithm_device._subject import (
    COMMAND_FILTER,
    MANIFEST_TOPIC,
    TELEMETRY_TOPIC,
    check_publish_topic,
    check_topic_filter,
    command_key,
    decode_command,
    is_valid_capability_key,
    telemetry_payload,
)

TYPE_CHECKING = False

MAX_METRICS = 64
"""The most metrics one reading may carry: one event holds up to this many."""
if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from qualithm_device.interfaces import Crypto, Session, Store, Transport

    CommandHandler = Callable[[object], None]

DEFAULT_PORT = 8883
DEFAULT_KEEPALIVE_S = 60
#: How old a credential gets before it renews.
RENEW_EVERY_S = 86_400
#: The most added to that, and waited after a late start, so a fleet doesn't renew together.
RENEW_SPREAD_S = 10_800
#: The least time between renewals while the credential has days left and the last one didn't work.
RENEW_RETRY_S = 900
#: The platform's default certificate lifetime, assumed for a certificate credential stored with no
#: expiry by an SDK that didn't keep it.
DEFAULT_CERT_LIFETIME_S = 30 * 24 * 60 * 60
#: The least time between early renewals after a gateway refuses the session as unavailable, which
#: is how a device learns the gateway it belongs on. Counted from the credential's issue: every
#: early renewal that works is stored, so a gateway that stays down keeps the device under the
#: platform's hourly renewal limit, restarts included. A Device also counts from its own last
#: attempt, failed or not, which a new connect() doesn't know of. Right after a claim the device
#: renews at once.
MOVED_RENEW_EVERY_S = 900
#: The least time between asking the platform about a device that isn't waiting to come back.
REFUSED_CHECK_EVERY_S = 900
#: The first server error status. A zone API that answers one, or doesn't answer, is retried once
#: at the provisioning URL, which forwards to the device's zone.
SERVER_ERROR = 500
_UNAUTHORIZED = 401
_CONFLICT = 409
DEFAULT_BUFFER_BYTES = 8192
"""How much memory the readings kept while offline may take: about 40 minutes of a Pico's
`system_info()` at one a minute, small enough to leave room for the next TLS handshake."""
#: What a kept reading takes beyond its payload on a 32-bit board: its header and list slot, and
#: rounding up to the heap's 16-byte blocks.
READING_OVERHEAD_BYTES = 32
#: The most readings the gateway takes in one batch.
MAX_BATCH_READINGS = 100
#: Where a batch stops growing, so sending one right after a TLS handshake needs only a small block
#: of memory.
BATCH_BYTES = 2048
#: How many batches go out at once, and the wait before each later one. The gateway drops what goes
#: over a device's publish budget: a burst of 60, then 20 a second.
BATCH_BURST = 40
BATCH_WAIT_MS = 50
#: How long a session stays up before a drop is a new one, not another failure to connect.
STABLE_S = 60
#: The PUBACK reason codes for a reading the gateway didn't store but may yet: it is busy, or over a
#: budget. Any other refusal would be the same however often the reading is sent.
_BUSY = 0x83
_QUOTA_EXCEEDED = 0x97
#: The reason that sets the team's used-up month apart from a budget that refills.
_MONTH_USED = "team's monthly events used"
_BATCH_START = b'{"readings": ['
_BATCH_JOIN = b", "
_BATCH_END = b"]}"


def resolve_broker(host: "str | None", port: "int | None", credential: Credential) -> Broker:
    """Choose the gateway: a configured host wins, otherwise the one the platform assigned.

    Args:
        host: The configured gateway host, or None to use the credential's.
        port: The configured port; overrides either source's.
        credential: The stored credential, carrying the broker from claim or enrollment.

    Returns:
        The gateway to connect to.

    Raises:
        GatewayError: Neither names a host.
    """
    if host:
        return Broker(host, port or DEFAULT_PORT)
    if credential.broker is not None:
        return Broker(credential.broker.host, port or credential.broker.port)
    raise GatewayError(
        "no broker host is configured and the stored credential has none from enrollment"
    )


def resolve_api_url(provisioning_url: str, credential: Credential) -> str:
    """Choose where the device renews: the zone API the platform named, else `provisioning_url`.

    The reverse of `resolve_broker`'s order: a stored API URL outranks the configured one, so a
    claimed device moves to another environment only by claiming it again.

    Args:
        provisioning_url: The configured provisioning API, which the claim went to.
        credential: The stored credential, carrying the API URL from claim, enrollment or renewal.

    Returns:
        The API's base URL.
    """
    return credential.api_url or provisioning_url


def renew_due(credential: Credential, now: float) -> bool:
    """Whether a credential is old enough to renew.

    Args:
        credential: The credential.
        now: The current Unix time.

    Returns:
        True once it is a day old, plus its own share of three hours, or two thirds of its lifetime
        have passed, whichever comes first; never for a token that doesn't expire. A certificate
        stored without its expiry is taken to have the platform's default lifetime.
    """
    lifetime = _lifetime(credential)
    if lifetime is None:
        return False
    issued, renew_by = lifetime
    return now >= renew_by or now >= issued + RENEW_EVERY_S + _spread(credential)


def _lifetime(credential: Credential) -> "tuple[int, int] | None":
    """When a credential was issued, and when two thirds of its lifetime have passed.

    From then on renewing comes before connecting. None for a token that doesn't expire.
    """
    expires = credential.expires_at_s()
    if expires is None and credential.kind != CERT:
        return None
    from qualithm_device._time import parse_iso  # noqa: PLC0415 -- only for an expiring credential

    issued = int(parse_iso(credential.issued_at))
    lifetime = DEFAULT_CERT_LIFETIME_S if expires is None else int(expires) - issued
    # Whole numbers: a board's floats are too coarse for a Unix time.
    return issued, issued + lifetime * 2 // 3


def _overdue(credential: Credential, now: float) -> bool:
    """Whether renewing can't wait any longer, so it comes before connecting."""
    lifetime = _lifetime(credential)
    return lifetime is not None and now >= lifetime[1]


def _spread(credential: Credential) -> int:
    """A credential's own share of `RENEW_SPREAD_S`, the same each time it is asked for."""
    share = 0
    for byte in (credential.device_id + credential.issued_at).encode():
        share = (share * 31 + byte) % RENEW_SPREAD_S
    return share


class Device:
    """A device with an open gateway session. Made by `connect()`.

    The session stays open on its own: a renewed credential reopens it, and a dropped one
    reconnects with `reconnect_delay` backoff, publishing the capabilities and subscribing again.
    While it is down, `publish_reading` keeps readings in memory and no call waits for the backoff.

    Attributes:
        credential: The credential the session authenticated with.
        renew_error: The last renewal failure, kept while the old credential is still valid.
        refusal: The gateway's last refusal of a reconnect, until a reconnect is accepted.
        reading_refusal: The gateway's last refusal of a reading, until it stores one.
    """

    def __init__(  # noqa: PLR0913, PLR0917 -- what connect() resolved, handed over whole
        self,
        session: "Session",
        credential: Credential,
        transport: "Transport",
        crypto: "Crypto | None",
        store: "Store",
        provisioning_url: str,
        now: "Callable[[], float]",
        manifest: "dict[str, object]",
        *,
        broker: "Broker | None" = None,
        broker_host: "str | None" = None,
        broker_port: "int | None" = None,
        moved: bool = False,
        renew_after: float = 0,
        keepalive_s: int = DEFAULT_KEEPALIVE_S,
        buffer_bytes: int = DEFAULT_BUFFER_BYTES,
        sleep_ms: "Callable[[int], None] | None" = None,
    ) -> None:
        """Take over an open session; use `connect()` rather than calling this."""
        self.credential = credential
        self.renew_error: RenewError | None = None
        self.refusal: GatewayRefusedError | None = None
        self.reading_refusal: PublishRefusedError | None = None
        self._session: Session | None = session
        self._closed = False
        self._transport = transport
        self._crypto = crypto
        self._store = store
        self._provisioning_url = provisioning_url
        self._now = now
        self._broker = broker
        self._broker_host = broker_host
        self._broker_port = broker_port
        #: Whether the platform sent this process to another gateway, which then outranks
        #: `broker_host` until the process ends.
        self._moved = moved
        #: When the last early renewal after an unavailable gateway ran, whether or not it worked.
        self._moved_tried_at: float | None = None
        #: Asks to come back while the gateway keeps refusing this device.
        self._refused_check = RefusedCheck()
        #: The other credential of the last renewal, until the gateway accepts one: the replaced
        #: one, or the renewed one once the device has gone back to the replaced one.
        self._standby: Credential | None = None
        self._went_back = False
        #: No renewal before then, so a fleet spreads out and a failed one waits its turn.
        self._renew_after = renew_after
        #: Renewals that failed in a row once renewing couldn't wait any longer.
        self._renew_failures = 0
        self._keepalive_s = keepalive_s
        self._sleep_ms = _sleep_ms if sleep_ms is None else sleep_ms
        self._handlers: dict[str, CommandHandler] = {}
        self._commands_subscribed = False
        self._filters: list[str] = []
        self._manifest = manifest
        self._declared = _declarations(manifest)
        self._buffer_bytes = buffer_bytes
        #: Encoded readings taken while offline, oldest first, and their total size.
        self._buffer: list[bytes] = []
        self._buffered = 0
        #: How many of the oldest readings were last sent as one batch, and its `msg-id`: sent
        #: again it is the same batch, so the gateway stores it once.
        self._batch: tuple[int, str] | None = None
        #: Whether the gateway may have stored that batch all the same: it gave no answer, or was
        #: too busy to be sure.
        self._unsure = False
        #: Refusals in a row of readings to send again, and the wait the last one started.
        self._held = 0
        self._held_at: float = 0
        self._held_ms = 0
        #: The last session's payload ceiling, checked before a reading is kept.
        self._limit = session.max_packet_size
        #: Whether the session has received a message. One that drops before that, and before
        #: `STABLE_S`, counts as a failed attempt, so a gateway that accepts the device and then
        #: drops it is backed off. An acknowledged publish proves nothing: one can come before
        #: every drop.
        self._proven = True
        self._opened_at: float = 0
        #: Failed attempts since a session last held, and the wait the last one started.
        self._failures = 0
        self._failed_at: float = 0
        self._wait_ms = 0

    def _live(self) -> "Session":
        """The open session, reconnecting first when it dropped.

        Raises:
            GatewayError: The device is closed, or it is offline and buffers readings.
        """
        session = self._connected()
        if session is None:
            raise GatewayError("the gateway session is down and hasn't reconnected yet")
        return session

    def _connected(self) -> "Session | None":
        """The open session, or None while offline.

        A dropped session gets one attempt, once the backoff has run out. A device that doesn't
        buffer readings waits here until the gateway accepts it instead.
        """
        if self._closed:
            raise GatewayError("device is closed")
        if self._session is not None:
            return self._session
        if not self._buffer_bytes:
            return self._reconnect()
        waited_ms = (self._now() - self._failed_at) * 1000
        # A clock set back would otherwise hold the device offline until it caught up.
        if self._failures and 0 <= waited_ms < self._wait_ms:
            return None
        return self._attempt()

    def _lost(self) -> None:
        """Drop a session that failed in use."""
        self._drop()
        if self._proven or self._now() - self._opened_at >= STABLE_S:
            self._failures = 0
        else:
            self._failed()

    def _failed(self, *, refused: bool = False) -> None:
        """Count a failed attempt and start the wait before the next one."""
        self._failures += 1
        self._failed_at = self._now()
        delay = refused_delay if refused else reconnect_delay
        self._wait_ms = delay(self._failures)

    def _drop(self) -> None:
        """Forget a session that failed, closing what is left of it."""
        session = self._session
        self._session = None
        if session is not None:
            try:  # noqa: SIM105 -- MicroPython has no contextlib
                session.close()
            except (OSError, MemoryError):
                pass

    def _reconnect(self) -> "Session":
        """Open a new session, retrying with backoff until the gateway accepts one.

        Raises:
            CredentialError: The device was deleted or its credential revoked: claim it again.
            GatewayError: No broker is known.
            PayloadTooLargeError: The manifest exceeds the new session's ceiling.
        """
        self._failures = 0
        while True:
            session = self._attempt()
            if session is not None:
                return session
            self._sleep_ms(self._wait_ms)

    def _attempt(self) -> "Session | None":
        """Try once to open a new session; None when that failed, which starts the backoff.

        A refusal is kept in `refusal` and retried after `refused_delay`, so a board
        comes back on its own once, for example, a connected-device slot frees.

        Raises:
            CredentialError: The device was deleted or its credential revoked: claim it again.
            GatewayError: No broker is known.
            PayloadTooLargeError: The manifest exceeds the new session's ceiling.
        """
        if self._went_back and _expired(self.credential, self._now()):
            self._swap_standby()
        if self._renew(overdue=True) or self._broker is None:
            self._broker = self._resolve_broker()
        broker = self._broker
        for followed in (False, True):
            try:
                session = self._resume(broker)
            except SessionRefusedError as err:
                self.refusal = _refused_error(broker, err)
                self._refused()
                return None
            except GatewayUnavailableError:
                pass
            except OSError as err:
                if isinstance(err, ShortOfMemoryError) or not _expired(
                    self.credential, self._now()
                ):
                    break
                # The clock may be wrong, so it stops nothing: the platform says.
                self.refusal = _refused_error(broker, err)
                self._refused()
                return None
            except PayloadTooLargeError:
                self._failed()
                raise
            except MemoryError:
                # The readings kept are what can give way, so the device gets back online.
                self._failed()
                if not self._buffer:
                    raise
                self._free_memory()
                return None
            else:
                self.refusal = None
                self._refused_check = RefusedCheck()
                self._accepted()
                return session
            # Straight to the gateway renewal named, once.
            if followed or not self._follow_moved_gateway(broker):
                break
            broker = self._broker
        self._failed()
        return None

    def _refused(self) -> None:
        """Count a refusal: right after a renewal, try the other credential before asking why.

        A credential that has ended asks to reconnect. Once a person allows the device, the new
        credential is stored and presented at once.

        Raises:
            CredentialError: The device was deleted or its credential revoked.
        """
        self._failed(refused=True)
        if self._standby is not None:
            self._swap_standby()
            return
        back = self._refused_check.refused(
            self.credential,
            self._transport,
            self._crypto,
            self._store,
            self._provisioning_url,
            self._now(),
        )
        if self._refused_check.waiting:
            self.refusal = GatewayRefusedError(WAITING_MESSAGE)
        if back is not None:
            self.credential = back
            self._broker = self._resolve_broker()
            self._wait_ms = 0

    def _swap_standby(self) -> None:
        """Present the other credential of the last renewal next.

        First the replaced one, then the renewed one again: the gateway may have ended the replaced
        one already, and can refuse a device for other reasons, so a refusal alone never discards
        the renewed one. It stays stored until the replaced one is accepted.
        """
        other = self._standby
        if other is None:
            return
        if self._went_back:
            self._standby = None
        elif _expired(other, self._now()):
            self._standby = None
            return
        else:
            self._standby = self.credential
        self._went_back = not self._went_back
        self.credential = other

    def _accepted(self) -> None:
        """The gateway took the credential: store it if it is the replaced one, and renew later."""
        now = self._now()
        if self._went_back:
            try:  # noqa: SIM105 -- MicroPython has no contextlib
                self._store.save(self.credential.to_dict())
            except OSError:
                pass  # The renewed one stays stored, and still works.
            self._renew_after = now + RENEW_RETRY_S
        elif now >= self._renew_after:
            self._renew_after = _spread_out(self.credential, now)
        self._standby = None
        self._went_back = False
        _came_back(self._store, self.credential)

    def _follow_moved_gateway(self, refused: Broker) -> bool:
        """Renew early after `refused` turned the session away as unavailable.

        Returns:
            True when the renewal names another gateway, which `_broker` now holds.
        """
        now = self._now()
        try:
            renewed = _renew_for_moved_gateway(
                self.credential,
                self._transport,
                self._crypto,
                self._store,
                self._provisioning_url,
                now,
                tried_at=self._moved_tried_at,
            )
        except OSError:
            # Renewed but not stored: still an attempt, so the next one waits its turn.
            self._moved_tried_at = now
            self._failed()
            raise
        if renewed is None:
            return False
        self._moved_tried_at = now
        if isinstance(renewed, RenewError):
            return False
        self._switch(renewed)
        if renewed.broker is None or renewed.broker == refused:
            return False
        self._broker = renewed.broker
        self._moved = True
        return True

    def _resolve_broker(self) -> Broker:
        """The gateway for the current credential: the one it names once the platform moved us."""
        host = None if self._moved else self._broker_host
        return resolve_broker(host, self._broker_port, self.credential)

    def _resume(self, broker: Broker) -> "Session":
        """Open a session at `broker`, publish the capabilities, subscribe, and send the buffer."""
        session = _open_session(self._transport, broker, self.credential, self._keepalive_s)
        self._session = session
        self._proven = False
        self._opened_at = self._now()
        self._limit = session.max_packet_size
        ready = False
        try:
            _publish_manifest(session, self._manifest)
            for topic_filter in self._filters:
                session.subscribe(topic_filter)
            if not self._holding():
                self._flush(session)
            ready = True
        finally:
            # Whatever went wrong, never leave a session open that is only partly set up.
            if not ready:
                self._drop()
        return session

    def _keep(self, reading: bytes) -> None:
        """Buffer a reading, dropping the oldest to make room; one that can't fit isn't kept."""
        size = len(reading) + READING_OVERHEAD_BYTES
        if size > self._buffer_bytes:
            return
        while self._buffered + size > self._buffer_bytes:
            # A batch that may be stored is only recognized whole: the oldest reading after it goes
            # first, then all of it.
            unsure = self._unsure_count()
            if 0 < unsure < len(self._buffer):
                self._buffered -= len(self._buffer.pop(unsure)) + READING_OVERHEAD_BYTES
            else:
                self._discard(unsure or 1)
        self._buffer.append(reading)
        self._buffered += size

    def _discard(self, count: int) -> None:
        """Remove the `count` oldest readings from the buffer, or as many as it holds.

        Copies nothing, since it runs when memory has run out.
        """
        for index in range(min(count, len(self._buffer))):
            self._buffered -= len(self._buffer[index]) + READING_OVERHEAD_BYTES
        del self._buffer[:count]
        self._batch = None
        self._unsure = False

    def _unsure_count(self) -> int:
        """How many of the oldest readings are a batch that may already be stored."""
        return self._batch[0] if self._unsure and self._batch is not None else 0

    def _free_memory(self) -> None:
        """Drop the older half of the buffer, and all of a batch that may already be stored."""
        self._discard(max((len(self._buffer) + 1) // 2, self._unsure_count()))

    def _holding(self) -> bool:
        """Whether the gateway refused readings for now and their wait hasn't run out."""
        # A clock set back would otherwise hold them until it caught up.
        return bool(self._held) and 0 <= (self._now() - self._held_at) * 1000 < self._held_ms

    def _flush(self, session: "Session") -> None:
        """Send the buffered readings, oldest first, until the gateway asks to wait.

        A batch leaves the buffer once the gateway stores it, or refuses it for good.
        """
        limit = session.max_packet_size
        sent = 0
        while self._buffer:
            count, msg_id = self._batch or (_batch_size(self._buffer, limit), _new_msg_id())
            body = _batch_body(self._buffer, count)
            if limit is not None and len(body) > limit:
                # This gateway's ceiling is the lower: a batch is cut again, a reading alone goes.
                if count > 1:
                    self._batch = None
                    self._unsure = False
                else:
                    self._discard(1)
                continue
            self._batch = (count, msg_id)
            if sent >= BATCH_BURST:
                self._sleep_ms(BATCH_WAIT_MS)
            sent += 1
            if not self._send(session, body, msg_id):
                return
            self._discard(count)

    def _flush_due(self, session: "Session") -> None:
        """Send the readings the gateway refused for now, once their wait has run out."""
        if not self._buffer or self._holding():
            return
        try:
            self._flush(session)
        except OSError:
            self._lost()
        except MemoryError:
            # An answer may be half read, so the session goes too.
            self._failed()
            self._free_memory()
            self._drop()

    def _send(self, session: "Session", body: bytes, msg_id: str) -> bool:
        """Publish readings and wait for the gateway's answer.

        A team that has used its month's events clears the buffer.

        Returns:
            Whether they are done with: stored, or refused for good. When not, they are to be sent
            again after `_held_ms`.

        Raises:
            OSError: The session failed.
        """
        try:
            session.publish(TELEMETRY_TOPIC, body, msg_id)
        except OSError:
            self._unsure = True
            raise
        except PublishRefusedError as err:
            self.reading_refusal = err
            self._unsure = self._unsure or err.code == _BUSY
            if err.code == _BUSY or (err.code == _QUOTA_EXCEEDED and err.reason != _MONTH_USED):
                self._held += 1
                self._held_at = self._now()
                self._held_ms = reconnect_delay(self._held)
                return False
            self._held = 0
            if err.code == _QUOTA_EXCEEDED:
                # Nothing kept will be stored before the month resets.
                self._discard(len(self._buffer))
            return True
        self.reading_refusal = None
        self._held = 0
        self._unsure = False
        return True

    def publish(self, topic: str, payload: "bytes | str") -> None:
        """Publish to a device-relative topic, reconnecting first when the session dropped.

        It goes at QoS 0: the gateway doesn't answer. `publish_reading` sends readings the gateway
        acknowledges.

        Args:
            topic: The topic, e.g. `telemetry`.
            payload: The message body; a str is sent as UTF-8.

        Raises:
            TopicError: The topic breaks the grammar.
            PayloadTooLargeError: The payload exceeds the ceiling the gateway advertised.
            CredentialError: The session dropped, and the device was deleted or its credential
                revoked.
            GatewayError: The device is closed or offline, or the publish failed on a fresh
                session too.
        """
        check_publish_topic(topic)
        body = payload.encode() if isinstance(payload, str) else payload
        for retry in (False, True):
            session = self._live()
            limit = session.max_packet_size
            if limit is not None and len(body) > limit:
                raise PayloadTooLargeError(limit, len(body))
            try:
                session.publish(topic, body)
            except OSError as err:
                self._lost()
                if retry:
                    raise GatewayError(f"publish to {topic} failed: {err}") from err
            else:
                return

    def publish_reading(self, metrics: "dict[str, float]", ts_ms: "int | None" = None) -> None:
        """Publish a reading the platform stores: each metric's name and number, at one time.

        While the session is down the reading is kept in memory, up to `connect()`'s
        `buffer_bytes`, and sent after the reconnect, before any newer one. When the memory is
        full, the oldest reading is dropped.

        The gateway answers each reading. One it is too busy for, or that is over a rate limit, is
        kept and sent again after a wait. One it refuses for good is
        dropped, and so is every kept reading once the team has used its month's events.
        `reading_refusal` holds the last refusal until a reading is stored.

        Args:
            metrics: The readings, e.g. `{"temperature": 21.4}`.
            ts_ms: When they were taken, in Unix milliseconds; now by default.

        Raises:
            TopicError: There are no metrics, a name is invalid, or a value isn't a number.
            TooManyMetricsError: The reading carries more than 64 metrics.
            PayloadTooLargeError: The reading exceeds the gateway's ceiling.
            CredentialError: The session dropped, and the device was deleted or its credential
                revoked.
            GatewayError: The device is closed; or, with buffering off, the publish failed on a
                fresh session too, or the gateway refused the reading for now.
        """
        if len(metrics) > MAX_METRICS:
            raise TooManyMetricsError(MAX_METRICS, len(metrics))
        when = int(self._now() * 1000) if ts_ms is None else ts_ms
        reading = telemetry_payload(metrics, when)
        msg_id = ""
        failure: OSError | PublishRefusedError | None = None
        for _ in range(2):
            session = self._connected()
            if self._limit is not None and len(reading) > self._limit:
                raise PayloadTooLargeError(self._limit, len(reading))
            if session is None:
                break
            # Older readings the gateway refused for now go first.
            self._flush_due(session)
            if self._buffer or self._session is None:
                break
            # Named only once it is sent: an id for each reading kept would fragment a small heap.
            msg_id = msg_id or _new_msg_id()
            try:
                if self._send(session, reading, msg_id):
                    return
            except OSError as err:
                failure = err
                self._lost()
            except MemoryError:
                # An answer may be half read, so the session goes too.
                self._failed()
                self._drop()
                raise
            else:
                failure = self.reading_refusal
                break
        if not self._buffer_bytes:
            raise GatewayError(f"publish to {TELEMETRY_TOPIC} failed: {failure}") from failure
        self._keep(reading)
        if failure is not None and len(self._buffer) == 1 and self._batch is None:
            # It goes again on its own, under the same id.
            self._batch = (1, msg_id)
        if self._batch is None:
            self._unsure = False

    def subscribe(self, topic_filter: str) -> None:
        """Subscribe to a device-relative topic filter, kept across reconnects.

        Args:
            topic_filter: The filter; `+` fills one level and `#` ends one.

        Raises:
            TopicError: The filter breaks the grammar.
            CredentialError: The session dropped, and the device was deleted or its credential
                revoked.
            GatewayError: The device is closed or offline, or the subscribe failed on a fresh
                session too.
        """
        check_topic_filter(topic_filter)
        if topic_filter in self._filters:
            return
        for retry in (False, True):
            session = self._live()
            try:
                session.subscribe(topic_filter)
            except OSError as err:
                self._lost()
                if retry:
                    raise GatewayError(f"subscribe to {topic_filter} failed: {err}") from err
            else:
                self._filters.append(topic_filter)
                return

    def on_command(self, key: str, handler: "CommandHandler") -> None:
        """Call `handler` for each command addressed to a capability.

        The handler gets the command's value, or None for a trigger. The first registration
        subscribes `command/#`.

        Args:
            key: The capability key.
            handler: Called with the value from `poll()`.

        Raises:
            CapabilityError: The key is invalid, or is a declared sensor, which is read-only.
            GatewayError: The device is closed, or the subscribe failed.
        """
        if not is_valid_capability_key(key):
            raise CapabilityError(f"invalid capability key: {key}")
        if _declared(self._declared, key, "sensor"):
            raise CapabilityError(f"capability {key} is a sensor and takes no commands")
        self._handlers[key] = handler
        if not self._commands_subscribed:
            self.subscribe(COMMAND_FILTER)
            self._commands_subscribed = True

    def declare_capabilities(self, capabilities: "Sequence[Mapping[str, object]]") -> None:
        """Replace the device's capabilities and publish the new manifest now.

        A reconnect publishes the new set again; a later `connect()` publishes the capabilities
        passed to it, so pass the same set there.

        Args:
            capabilities: At least one capability declaration, each with a unique key.

        Raises:
            CapabilityError: The list is empty or a declaration is invalid.
            PayloadTooLargeError: The manifest exceeds the gateway's ceiling.
            GatewayError: The device is closed, or the publish failed.
        """
        manifest = build_manifest(capabilities)
        self.publish(MANIFEST_TOPIC, json.dumps(manifest))
        self._manifest = manifest
        self._declared = _declarations(manifest)

    def poll(self) -> "list[tuple[str, bytes]]":
        """Service the session, run command handlers, and return every other message.

        A dropped session makes one attempt to reconnect first, once `reconnect_delay` has passed
        since the last; while it is down there are no messages.
        A command with no handler, whose payload doesn't decode, or whose value doesn't fit the
        declared capability comes back with the rest; its handler isn't called.

        Returns:
            The (topic, payload) pairs received since the last poll that no handler took.

        Raises:
            CredentialError: The session dropped, and the device was deleted or its credential
                revoked.
            GatewayError: The device is closed; or, with buffering off, a fresh session dropped
                too.
        """
        messages: list[tuple[str, bytes]] = []
        for retry in (False, True):
            session = self._connected()
            if session is None:
                return []
            try:
                messages = session.poll()
            except OSError as err:
                self._lost()
                if retry and not self._buffer_bytes:
                    raise GatewayError(f"session dropped: {err}") from err
            else:
                self._proven = self._proven or bool(messages)
                break
        rest: list[tuple[str, bytes]] = []
        for topic, payload in messages:
            key = command_key(topic)
            handler = None if key is None else self._handlers.get(key)
            if handler is None:
                rest.append((topic, payload))
                continue
            try:
                command = decode_command(payload)
            except TopicError:
                rest.append((topic, payload))
                continue
            entry = self._declared.get(key)  # pyright: ignore[reportArgumentType] -- a handler's key is a str
            if entry is not None and not fits_declaration(entry, command):
                rest.append((topic, payload))
                continue
            handler(None if command.trigger else command.value)
        # After the handlers, which may have closed the device or lost the session.
        if self._session is not None:
            self._flush_due(self._session)
        return rest

    def _renew(self, *, overdue: bool = False) -> bool:
        """Renew the credential once it is due and store the new one; keep a failure.

        Args:
            overdue: Only renew when it can't wait. A reconnect asks that, so a fleet back from an
                outage connects first instead of renewing all at once.
        """
        now = self._now()
        # A clock set back would otherwise hold a renewal until it caught up.
        if 0 < self._renew_after - now <= RENEW_SPREAD_S:
            return False
        if self.credential.return_secret is not None:
            return False  # It has ended, so it can only ask to come back.
        last_call = _overdue(self.credential, now)
        if not last_call and (overdue or not renew_due(self.credential, now)):
            return False
        renewed = _renew_now(
            self.credential, self._transport, self._crypto, self._provisioning_url, now
        )
        if isinstance(renewed, Credential):
            renewed = _keep_renewed(self._store, renewed, self.credential)
        if isinstance(renewed, RenewError):
            self.renew_error = renewed
            wait_s = RENEW_RETRY_S
            if last_call:
                # Sooner, but never on every pass of the board's loop.
                self._renew_failures += 1
                wait_s = refused_delay(self._renew_failures) // 1000
            self._renew_after = now + wait_s
            return False
        self._switch(renewed)
        return True

    def _switch(self, renewed: Credential) -> None:
        """Use a renewed credential, keeping the replaced one until the gateway accepts one."""
        self._standby = self.credential
        self._went_back = False
        self.credential = renewed
        self.renew_error = None
        self._renew_failures = 0

    def renew_if_due(self) -> bool:
        """Renew the credential once it is due, store it, and reopen the session on it.

        That is daily, or two thirds through the lifetime of a credential that lives less than
        about a day and a half. After a late start, it waits a random share of three hours, so a
        fleet back from an outage doesn't renew all at once.

        The renewed credential is stored and read back before it is used, and the old one works
        until then: when the gateway refuses the renewed one, the device goes back to the old one
        and renews again later. A failure is kept in `renew_error` while the current credential is
        still valid, and retried later.

        While the session is down this is one more call that may reconnect. That renews first only
        once two thirds of the lifetime have passed.

        Returns:
            True when a renewed credential was stored.

        Raises:
            CredentialError: The session dropped, and the device was deleted or its credential
                revoked.
            GatewayError: No broker is known for the renewed credential.
        """
        if self._session is None and self._buffer_bytes and not self._closed:
            before = self.credential
            self._connected()
            return self.credential is not before
        if not self._renew():
            return False
        self._broker = self._resolve_broker()
        if not self._closed:
            self._drop()
            self._connected()
        return True

    def close(self) -> None:
        """Disconnect. The device can't be used afterwards; `connect()` again to reconnect."""
        self._closed = True
        self._drop()


def _new_msg_id() -> str:
    """A `msg-id` no other message of the device has."""
    return binascii.hexlify(os.urandom(8)).decode()


def _batch_size(buffer: "list[bytes]", limit: "int | None") -> int:
    """How many readings the next payload from `buffer` takes.

    Args:
        buffer: Encoded readings, oldest first; at least one.
        limit: The gateway's payload ceiling, if it named one.
    """
    ceiling = BATCH_BYTES if limit is None else min(BATCH_BYTES, limit)
    size = len(_BATCH_START) + len(_BATCH_END) + len(buffer[0])
    count = 1
    while count < len(buffer) and count < MAX_BATCH_READINGS:
        size += len(_BATCH_JOIN) + len(buffer[count])
        if size > ceiling:
            break
        count += 1
    return count


def _batch_body(buffer: "list[bytes]", count: int) -> bytes:
    """The payload carrying the first `count` readings of `buffer`."""
    if count == 1:
        return buffer[0]
    parts = [_BATCH_START, buffer[0]]
    for reading in buffer[1:count]:
        parts.append(_BATCH_JOIN)
        parts.append(reading)
    parts.append(_BATCH_END)
    # One join, so the body is only ever in memory once.
    return b"".join(parts)


def _publish_manifest(session: "Session", manifest: "dict[str, object]") -> None:
    """Publish the capability manifest on `session`.

    Raises:
        PayloadTooLargeError: It exceeds the session's ceiling.
        OSError: The publish failed.
    """
    body = json.dumps(manifest).encode()
    limit = session.max_packet_size
    if limit is not None and len(body) > limit:
        raise PayloadTooLargeError(limit, len(body))
    session.publish(MANIFEST_TOPIC, body)


def _sleep_ms(ms: int) -> None:
    """Wait `ms` milliseconds."""
    time.sleep(ms / 1000)


def _declarations(manifest: "dict[str, object]") -> "dict[str, dict[str, object]]":
    """A manifest's entries by capability key."""
    entries: list[dict[str, object]] = manifest["capabilities"]  # pyright: ignore[reportAssignmentType] -- build_manifest's shape
    return {entry["key"]: entry for entry in entries}  # pyright: ignore[reportReturnType] -- keys are str


def _declared(declared: "dict[str, dict[str, object]]", key: str, kind: str) -> bool:
    """Whether `key` is declared with type `kind`."""
    entry = declared.get(key)
    return entry is not None and entry["type"] == kind


def _open_session(
    transport: "Transport", broker: Broker, credential: Credential, keepalive_s: int
) -> "Session":
    """Open the gateway session, presenting `credential`."""
    is_cert = credential.kind == CERT
    return transport.open(
        broker.host,
        broker.port,
        credential.device_id,
        None if is_cert else credential.device_id,
        None if is_cert else credential.token,
        credential.private_key_pem if is_cert else None,
        credential.certificate_pem if is_cert else None,
        keepalive_s,
    )


def _gateway_error(broker: Broker, err: OSError) -> "GatewayError | LowMemoryError":
    """The error for a session the gateway at `broker` didn't open."""
    if isinstance(err, ShortOfMemoryError):
        return LowMemoryError(str(err))
    if isinstance(err, SessionRefusedError):
        return _refused_error(broker, err)
    return GatewayError(f"failed to connect to the gateway at {broker.host}:{broker.port}: {err}")


def _came_back(store: "Store", credential: Credential) -> None:
    """Drop what an accepted credential kept in case the device couldn't come back with it."""
    if not _is_returning(credential):
        return
    credential.return_secret = None
    credential.ended = None
    try:  # noqa: SIM105 -- MicroPython has no contextlib
        store.save(credential.to_dict())
    except OSError:
        pass  # What is stored still works, and the next start drops it.


def _refused_error(broker: Broker, err: OSError) -> GatewayRefusedError:
    """The error for a session the gateway at `broker` refused."""
    return GatewayRefusedError(
        f"failed to connect to the gateway at {broker.host}:{broker.port}: {err}"
    )


def _renew_for_moved_gateway(  # noqa: PLR0913, PLR0917 -- what connect() holds, handed over whole
    credential: Credential,
    transport: "Transport",
    crypto: "Crypto | None",
    store: "Store",
    provisioning_url: str,
    now: float,
    *,
    tried_at: "float | None" = None,
    claimed: bool = False,
) -> "Credential | RenewError | None":
    """Renew early after an unavailable gateway, to learn the gateway the device belongs on.

    The renewal is stored whichever gateway it names, so the wait before the next early one holds
    across restarts.

    Returns:
        The stored renewal; the renewal's error; or None when `MOVED_RENEW_EVERY_S` hasn't passed
        since the credential's issue and `tried_at`, the last early attempt. A device `claimed`
        just now renews at once.
    """
    from qualithm_device._time import parse_iso  # noqa: PLC0415 -- only after a refusal

    since = parse_iso(credential.issued_at)
    if tried_at is not None and tried_at > since:
        since = tried_at
    if not claimed and now < since + MOVED_RENEW_EVERY_S:
        return None
    renewed = _renew_now(credential, transport, crypto, provisioning_url, now)
    if isinstance(renewed, Credential):
        return _keep_renewed(store, renewed, credential)
    return renewed


def _expired(credential: Credential, now: float) -> bool:
    """Whether the credential's expiry has passed."""
    expires = credential.expires_at_s()
    return expires is not None and now >= expires


def _spread_out(credential: Credential, now: float) -> float:
    """The earliest time to renew after connecting at `now`: at once, or later when it is overdue.

    A random share of `RENEW_SPREAD_S`, never past two thirds of the credential's lifetime.
    """
    lifetime = _lifetime(credential)
    if lifetime is None or now >= lifetime[1] or not renew_due(credential, now):
        return now
    import random  # noqa: PLC0415 -- only after a late start

    return min(lifetime[1], int(now) + int(random.random() * RENEW_SPREAD_S))  # noqa: S311 -- spreads load, guards nothing


def _keep_renewed(
    store: "Store", renewed: Credential, replaced: Credential
) -> "Credential | RenewError":
    """Store a renewed credential and read it back, so one the store damaged is never used.

    Returns:
        `renewed`, or an error when it doesn't read back, with `replaced` stored again.

    Raises:
        OSError: The store couldn't write.
    """
    saved = renewed.to_dict()
    store.save(saved)
    try:
        if store.load() == saved:
            return renewed
    except (OSError, ValueError, MemoryError, CredentialError):
        pass
    store.save(replaced.to_dict())
    return RenewError(
        "the store did not keep the renewed credential: the device stays on the one it has"
    )


WAITING_MESSAGE = (
    "the credential has ended: the device is waiting for someone on its team to allow it"
)


class RefusedCheck:
    """Asks to come back while the gateway keeps refusing the device.

    The gateway's refusal doesn't say why: a credential that ended gets the same one as a device
    that is parked or over its team's plan limit. The platform tells them apart.

    Attributes:
        waiting: Whether the platform waits for a person to let the device back in.
        wait_s: The least time before asking again.
    """

    def __init__(self, patience: int = 2) -> None:
        """Start with no refusals, asking from the `patience`th in a row."""
        self.waiting = False
        self.wait_s = REFUSED_CHECK_EVERY_S
        self._patience = patience
        self._refusals = 0
        self._asked_at: float | None = None
        #: A credential with its request's secret that the store hasn't taken yet.
        self.unsaved: Credential | None = None

    def refused(  # noqa: PLR0913, PLR0917 -- what connect() holds, handed over whole
        self,
        credential: Credential,
        transport: "Transport",
        crypto: "Crypto | None",
        store: "Store",
        provisioning_url: str,
        now: float,
    ) -> "Credential | None":
        """Count a refusal, and ask once it is time to.

        One refusal can pass by itself, as when a credential has only just been issued, unless the
        device is already waiting to come back.

        Args:
            credential: The refused credential. It keeps the secret of a new request.
            transport: The board's HTTPS client.
            crypto: Signs for a certificate; without it, one isn't asked about.
            store: Where the credential is stored.
            provisioning_url: The provisioning API's base URL.
            now: The current Unix time.

        Returns:
            Another credential to present next, already stored, or None.

        Raises:
            CredentialError: The device was deleted or its credential revoked.
        """
        self._refusals += 1
        if self._refusals < self._patience and not _is_returning(credential):
            return None
        # A clock set back asks early rather than not at all.
        if self._asked_at is not None and 0 <= now - self._asked_at < self.wait_s:
            return None
        self._asked_at = now
        self.wait_s = REFUSED_CHECK_EVERY_S
        self._keep(store)
        try:
            return self._ask(credential, transport, crypto, store, provisioning_url, now)
        except (ReturnError, OSError, MemoryError) as err:
            # Not reached, not kept by the store, or the credential still works: ask again later.
            if isinstance(err, ReturnError) and err.status == _CONFLICT:
                self.waiting = False
            return None

    def _keep(self, store: "Store") -> None:
        """Store a request's secret, or hold on to it until the store takes it."""
        if self.unsaved is not None:
            try:
                store.save(self.unsaved.to_dict())
            except OSError:
                return
            self.unsaved = None

    def _ask(  # noqa: PLR0913, PLR0917 -- as refused()
        self,
        credential: Credential,
        transport: "Transport",
        crypto: "Crypto | None",
        store: "Store",
        provisioning_url: str,
        now: float,
    ) -> "Credential | None":
        try:
            answer = _ask_at(transport, crypto, provisioning_url, credential, now)
        except ReturnError as err:
            if err.status != _UNAUTHORIZED:
                raise
            if credential.ended is None:
                raise CredentialError(
                    "the platform no longer accepts this device: it was deleted, or its credential"
                    " was revoked. Delete it in the app if it's still there, then run"
                    " `qualithm deploy` to claim the board again"
                ) from err
            # The approval was taken back before its credential was used: ask with the old one.
            self.unsaved = credential.ended
            self._keep(store)
            self._asked_at = None
            return credential.ended
        if isinstance(answer, Waiting):
            self.waiting = True
            self.wait_s = answer.ask_again_s
            if answer.secret is not None:
                credential.return_secret = answer.secret
                self.unsaved = credential
                self._keep(store)
            return None
        self.waiting = False
        credential.ended = None
        answer.ended = credential
        kept = _keep_renewed(store, answer, credential)
        if isinstance(kept, RenewError):
            return None
        self.unsaved = None
        # Soon again if the new one is refused, as when the approval was taken back.
        self.wait_s = DEFAULT_ASK_AGAIN_S
        return kept


def refused_check(  # noqa: PLR0913 -- what connect() takes, handed over whole
    transport: "Transport",
    store: "Store",
    provisioning_url: str,
    now: "Callable[[], float]",
    *,
    crypto: "Crypto | None" = None,
    patience: int = 2,
) -> "Callable[[], int | None]":
    """A `RefusedCheck` on the stored credential, for a device that isn't connected yet.

    Args:
        transport: The board's HTTPS client.
        store: Where the credential is stored.
        provisioning_url: The provisioning API's base URL.
        now: The clock, in Unix seconds.
        crypto: Signs for a certificate credential.
        patience: The refusals in a row before it asks.

    Returns:
        A function to call at each refusal, which raises as `RefusedCheck.refused` does. It returns
        0 when another credential is stored to connect with, the seconds to wait for a device on
        its way back, or None when there is nothing to wait for.
    """
    check = RefusedCheck(patience)

    def refused() -> "int | None":
        stored = store.load()
        if stored is None:
            return None
        credential = Credential.from_dict(stored) if check.unsaved is None else check.unsaved
        back = check.refused(credential, transport, crypto, store, provisioning_url, now())
        if back is not None:
            return 0
        return check.wait_s if check.waiting or _is_returning(credential) else None

    return refused


def _is_returning(credential: Credential) -> bool:
    """Whether its device asked to come back and the gateway hasn't accepted it since."""
    return credential.return_secret is not None or credential.ended is not None


def is_returning(store: "Store") -> bool:
    """Whether the stored credential's device is on its way back.

    Args:
        store: Where the credential is stored.

    Returns:
        True from its first ask until the gateway accepts it.
    """
    stored = store.load()
    return stored is not None and _is_returning(Credential.from_dict(stored))


def _ask_at(
    transport: "Transport",
    crypto: "Crypto | None",
    provisioning_url: str,
    credential: Credential,
    now: float,
) -> "Credential | Waiting":
    """Ask to come back at the API `resolve_api_url` chooses, then where `_renew_at` would.

    A zone's API knows only its own devices, so its 401 is checked at the provisioning URL too,
    which finds one that has moved.

    Raises:
        ReturnError: The platform wasn't reached or refused.
    """
    api_url = resolve_api_url(provisioning_url, credential)
    try:
        return ask_to_return(transport, crypto, api_url, credential, now)
    except ReturnError as err:
        final = err.status is not None and err.status < SERVER_ERROR
        if (final and err.status != _UNAUTHORIZED) or _origin(api_url) == _origin(provisioning_url):
            raise
    return ask_to_return(transport, crypto, provisioning_url, credential, now)


def _renew_now(
    credential: Credential,
    transport: "Transport",
    crypto: "Crypto | None",
    provisioning_url: str,
    now: float,
) -> "Credential | RenewError":
    """The renewed credential, or the renewal's error."""
    if credential.kind == CERT and crypto is None:
        return RenewError("a certificate credential needs crypto to renew")
    try:
        return _renew_at(transport, crypto, provisioning_url, credential, now)  # pyright: ignore[reportArgumentType] -- crypto is only read for a certificate
    except RenewError as err:
        return err


def _renew_at(
    transport: "Transport",
    crypto: "Crypto",
    provisioning_url: str,
    credential: Credential,
    now: float,
) -> Credential:
    """Renew at the API `resolve_api_url` chooses.

    A renewal that gets no HTTP response or a server error (5xx) at a learned zone API is tried
    once more at `provisioning_url`, which forwards it to the device's zone. Any other HTTP status
    ends the attempt.

    Raises:
        RenewError: The renewal failed.
    """
    api_url = resolve_api_url(provisioning_url, credential)
    try:
        return renew(transport, crypto, api_url, credential, now)
    except RenewError as err:
        answered = err.status is not None and err.status < SERVER_ERROR
        if answered or _origin(api_url) == _origin(provisioning_url):
            raise
    return renew(transport, crypto, provisioning_url, credential, now)


def _renew_first(  # noqa: PLR0913, PLR0917 -- what connect() holds, handed over whole
    credential: Credential,
    transport: "Transport",
    crypto: "Crypto | None",
    store: "Store",
    provisioning_url: str,
    now: float,
) -> "tuple[Credential, Credential | None, RenewError | None]":
    """Renew before connecting when that can't wait.

    Returns:
        The credential to connect with, the one it replaced, if any, and a failed renewal's error.
    """
    # One that has asked to come back has ended, so it can't renew.
    if credential.return_secret is not None or not _overdue(credential, now):
        return credential, None, None
    renewed = _renew_now(credential, transport, crypto, provisioning_url, now)
    if isinstance(renewed, Credential):
        renewed = _keep_renewed(store, renewed, credential)
    if isinstance(renewed, RenewError):
        return credential, None, renewed
    return renewed, credential, None


def _open_replaced(  # noqa: PLR0913, PLR0917 -- what connect() holds, handed over whole
    transport: "Transport",
    broker: Broker,
    replaced: Credential,
    store: "Store",
    keepalive_s: int,
    refusal: SessionRefusedError,
) -> "Session":
    """Open the session with the replaced credential, the renewed one having been refused.

    Raises:
        GatewayRefusedError: That failed too. The renewed one stays stored, since the gateway may
            have ended the replaced one already.
    """
    try:
        session = _open_session(transport, broker, replaced, keepalive_s)
    except OSError:
        raise _refused_error(broker, refusal) from refusal
    store.save(replaced.to_dict())
    return session


def _origin(url: str) -> str:
    """`url` as `parse_api_url` normalizes an https origin, else without its trailing slash."""
    return parse_api_url(url) or url.rstrip("/")


def connect(  # noqa: PLR0913, PLR0915 -- the hero API takes every option by keyword and runs straight through
    provisioning_url: str,
    transport: "Transport",
    store: "Store",
    *,
    capabilities: "Sequence[Mapping[str, object]] | None" = None,
    crypto: "Crypto | None" = None,
    claim_code: "str | None" = None,
    name: "str | None" = None,
    broker_host: "str | None" = None,
    broker_port: "int | None" = None,
    keepalive_s: int = DEFAULT_KEEPALIVE_S,
    buffer_bytes: int = DEFAULT_BUFFER_BYTES,
    now: "Callable[[], float] | None" = None,
    virtual: bool = False,
) -> Device:
    """Claim once and open the gateway session, renewing first when that can't wait.

    On first boot the claim code is exchanged and the credential stored; every later boot loads
    it and skips claiming, since a claim code works once. Every connect publishes the capability
    manifest to the reserved `capabilities` topic, so dashboards and automations list what the
    device declares.

    A gateway that refuses the session as unavailable sends the device to another one: the device
    renews early to learn which, at once right after a claim and otherwise once the credential is
    `MOVED_RENEW_EVERY_S` old.

    Args:
        provisioning_url: The provisioning API for the claim code's environment, e.g.
            `https://api.qualithm.com`. The claim goes there, and so does a renewal when the
            platform has named no zone API or the zone API gives no HTTP response or a server
            error (5xx).
        transport: The board's HTTPS and MQTT clients.
        store: Where the credential persists.
        capabilities: What the device can do or report, at least one declaration, e.g.
            `[{"key": "temperature", "type": "sensor", "metric": "temperature",
            "unit": "celsius"}]`. Checked before anything else.
        crypto: Key generation and signing; needed only for a certificate credential.
        claim_code: The single-use claim code, read only when nothing is stored.
        name: A human-friendly device name set at claim.
        broker_host: The gateway to use instead of the one the platform assigned, until the
            platform sends the device to another gateway for the rest of the process.
        broker_port: The gateway port, overriding either source's.
        keepalive_s: The MQTT keep-alive interval.
        buffer_bytes: How much memory the readings taken while offline may use. When it is full
            the oldest is dropped. 0 turns buffering off: each call then waits until the gateway
            accepts the device again.
        now: The clock, in Unix seconds; `time.time` by default.
        virtual: Declare the device virtual at claim: it runs on a host, not a board.

    Returns:
        The connected device.

    Raises:
        CapabilityError: No capabilities are declared, or a declaration is invalid.
        CredentialError: Nothing is stored and there's no claim code, or the stored credential
            is malformed.
        ClaimError: The claim failed.
        LowMemoryError: The board hasn't enough free memory for TLS.
        GatewayError: No broker is known, the gateway refused the session, or the manifest
            publish failed.
        PayloadTooLargeError: The manifest exceeds the gateway's ceiling.
    """
    # Before claiming, so a bad declaration never spends the single-use claim code.
    manifest = build_manifest(capabilities)
    clock = time.time if now is None else now
    stored = store.load()
    claimed = False
    if stored is not None:
        credential = Credential.from_dict(stored)
    elif claim_code:
        credential = claim(
            transport, provisioning_url, claim_code, clock(), name=name, virtual=virtual
        )
        store.save(credential.to_dict())
        claimed = True
    else:
        raise CredentialError("no stored credential and no claim code provided")

    credential, replaced, renew_error = _renew_first(
        credential, transport, crypto, store, provisioning_url, clock()
    )

    broker = resolve_broker(broker_host, broker_port, credential)
    moved = False
    try:
        session = _open_session(transport, broker, credential, keepalive_s)
    except GatewayUnavailableError as err:
        # The device belongs on another gateway, which renewal names.
        renewed = _renew_for_moved_gateway(
            credential, transport, crypto, store, provisioning_url, clock(), claimed=claimed
        )
        if (
            not isinstance(renewed, Credential)
            or renewed.broker is None
            or renewed.broker == broker
        ):
            raise _gateway_error(broker, err) from err
        credential = renewed
        broker = renewed.broker
        renew_error = None
        moved = True
        try:
            session = _open_session(transport, broker, credential, keepalive_s)
        except OSError as retry_err:
            raise _gateway_error(broker, retry_err) from retry_err
    except SessionRefusedError as err:
        if replaced is None:
            raise _gateway_error(broker, err) from err
        session = _open_replaced(transport, broker, replaced, store, keepalive_s, err)
        credential = replaced
    except OSError as err:
        if not isinstance(err, ShortOfMemoryError) and _expired(credential, clock()):
            # Not for the clock to settle, which may be wrong: a refusal has the platform asked.
            raise _refused_error(broker, err) from err
        raise _gateway_error(broker, err) from err
    _came_back(store, credential)
    device = Device(
        session,
        credential,
        transport,
        crypto,
        store,
        provisioning_url,
        clock,
        manifest,
        broker=broker,
        broker_host=broker_host,
        broker_port=broker_port,
        moved=moved,
        renew_after=clock() + RENEW_RETRY_S
        if credential is replaced
        else _spread_out(credential, clock()),
        keepalive_s=keepalive_s,
        buffer_bytes=buffer_bytes,
    )
    device.renew_error = renew_error
    try:
        _publish_manifest(session, manifest)
    except OSError as err:
        device.close()
        raise GatewayError(f"publish to {MANIFEST_TOPIC} failed: {err}") from err
    except PayloadTooLargeError:
        device.close()
        raise
    return device
