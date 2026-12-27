"""HTTPS, MQTT and the credential file over MicroPython's sockets and TLS.

Shared by the adapters that run MicroPython: a Pico on its flash, and a virtual device on the
host's Unix port.
"""

import gc
import json
import os
import socket
import time

import tls

from qualithm_device._errors import CredentialError, ShortOfMemoryError
from qualithm_device._mqtt import Session, read_exact
from qualithm_device._roots import ROOTS

#: How too little memory surfaces in a TLS connection: ENOMEM; EBUSY, which is also how
#: MicroPython reports mbedTLS's MBEDTLS_ERR_MPI_ALLOC_FAILED; lwIP's ENOBUFS; and ETIMEDOUT, when
#: the board can't hold the packets that arrive.
_MEMORY_ERRNOS = (12, 16, 105, 116)
#: The least ESP-IDF heap a handshake gets by with. An ESP32-C3 needed about 44 KB: one with 50 KB
#: free passed every handshake, one with 36 KB failed them all.
TLS_FLOOR_BYTES = 45 * 1024

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable

    from tls import SSLSocket as Stream

DEFAULT_STORE_PATH = "/qualithm-credential.json"
DEFAULT_TIMEOUT_S = 10
_HTTPS_PORT = 443


def _context(cadata: str, key_pem: "str | None", cert_pem: "str | None") -> "tls.SSLContext":
    # A handshake needs tens of kilobytes at once. Right after boot, the garbage from importing
    # the program leaves an ESP32-C3 short of that until collected, and the handshake fails with
    # ENOMEM; collecting first also frees a failed attempt's socket and TLS context for a retry.
    gc.collect()
    context = tls.SSLContext(tls.PROTOCOL_TLS_CLIENT)
    context.verify_mode = tls.CERT_REQUIRED
    context.load_verify_locations(cadata)
    if key_pem is not None and cert_pem is not None:
        context.load_cert_chain(cert_pem, key_pem)
    return context


def _split_url(url: str) -> "tuple[str, int, str]":
    """The host, port and path of an https URL."""
    if not url.startswith("https://"):
        raise OSError(f"only https URLs are supported: {url}")
    rest = url[len("https://") :]
    slash = rest.find("/")
    authority, path = (rest, "/") if slash < 0 else (rest[:slash], rest[slash:])
    host, _, port = authority.partition(":")
    try:
        return host, int(port) if port else _HTTPS_PORT, path
    except ValueError:
        raise OSError(f"invalid port in {url}") from None


def _read_chunked(stream: "Stream") -> bytes:
    body = b""
    while True:
        size = int(stream.readline().split(b";")[0].strip(), 16)
        if size == 0:
            while stream.readline() not in (b"", b"\r\n"):
                pass
            return body
        body += read_exact(stream, size)
        stream.readline()


def _read_to_end(stream: "Stream") -> bytes:
    body = b""
    while True:
        chunk = stream.read(512)
        if not chunk:
            return body
        body += chunk


def _read_response(stream: "Stream") -> "tuple[int, bytes]":
    status_line = stream.readline().split(None, 2)
    if len(status_line) < 2 or not status_line[0].startswith(b"HTTP/"):  # noqa: PLR2004 -- version and code
        raise OSError("the server's response has no status line")
    status = int(status_line[1])
    length = None
    chunked = False
    while True:
        line = stream.readline()
        if line in (b"", b"\r\n"):
            break
        name, _, value = line.partition(b":")
        name = name.strip().lower()
        if name == b"content-length":
            length = int(value.strip())
        elif name == b"transfer-encoding" and b"chunked" in value.lower():
            chunked = True
    if chunked:
        return status, _read_chunked(stream)
    if length is not None:
        return status, read_exact(stream, length)
    return status, _read_to_end(stream)


def _short_of_memory(err: OSError) -> "ShortOfMemoryError | None":
    """The error for a connection that failed for lack of memory, or None when it had enough.

    The numbers alone don't say: EBUSY can be a busy resource, and a timeout a slow network. So the
    ESP-IDF heap, where mbedTLS and lwIP allocate, must be below what a handshake needs too.
    """
    if not err.args or err.args[0] not in _MEMORY_ERRNOS:
        return None
    try:
        import esp32  # noqa: PLC0415 -- only an ESP32 has it
    except ImportError:
        return None
    free = sum([region[1] for region in esp32.idf_heap_info(esp32.HEAP_DATA)])
    if free >= TLS_FLOOR_BYTES:
        return None
    return ShortOfMemoryError(
        "not enough memory for tls on this board: %d bytes free, and it needs about %d"
        % (free, TLS_FLOOR_BYTES)
    )


class Transport:
    """HTTPS and MQTT over the board's TLS, verifying every certificate."""

    def __init__(
        self,
        *,
        cadata: str = ROOTS,
        timeout_s: int = DEFAULT_TIMEOUT_S,
        now: "Callable[[], float] | None" = None,
    ) -> None:
        """Set what the connections trust and how long they wait.

        Args:
            cadata: The PEM roots a server's chain must end at; the platform's by default.
            timeout_s: How long a connection waits on the network.
            now: The clock, in Unix seconds, for MQTT keep-alive; `time.time` by default.
        """
        self._cadata = cadata
        self._timeout_s = timeout_s
        self._now = time.time if now is None else now
        self._commands: list[bytes] = []

    def _dial(
        self, host: str, port: int, key_pem: "str | None", cert_pem: "str | None"
    ) -> "tuple[socket.socket, Stream]":
        """Open a socket and TLS over it, verifying the server's certificate."""
        family, kind, proto, _, address = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)[0]
        raw = socket.socket(family, kind, proto)
        try:
            raw.settimeout(self._timeout_s)
            raw.connect(address)
            context = _context(self._cadata, key_pem, cert_pem)
            try:
                return raw, context.wrap_socket(raw, server_hostname=host)
            except ValueError as err:
                # MicroPython raises a certificate that doesn't verify as a ValueError.
                raise OSError(f"couldn't verify {host}: {err}") from err
        except OSError as err:
            raw.close()
            short = _short_of_memory(err)
            if short is not None:
                raise short from err
            raise
        except ValueError:
            # The device's own key or certificate, or the roots, can't be read.
            raw.close()
            raise

    def request(
        self, method: str, url: str, headers: "dict[str, str]", body: "bytes | None"
    ) -> "tuple[int, bytes]":
        """Make one HTTPS request on its own connection.

        Args:
            method: The HTTP method.
            url: An https URL.
            headers: The request headers.
            body: The request body, or None.

        Returns:
            The status and body.

        Raises:
            ShortOfMemoryError: The board hasn't the memory for TLS.
            OSError: The URL isn't https, the server is unreachable or its certificate doesn't
                verify, or the response is malformed.
        """
        host, port, path = _split_url(url)
        _, stream = self._dial(host, port, None, None)
        try:
            head = "%s %s HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n" % (method, path, host)
            for name, value in headers.items():
                head += "%s: %s\r\n" % (name, value)
            if body is not None:
                head += "Content-Length: %d\r\n" % len(body)
            stream.write((head + "\r\n").encode())
            if body:
                stream.write(body)
            return _read_response(stream)
        except ValueError as err:
            raise OSError(f"malformed response from {host}: {err}") from err
        finally:
            stream.close()

    def open(  # noqa: PLR0913, PLR0917 -- one argument per CONNECT field
        self,
        host: str,
        port: int,
        client_id: str,
        username: "str | None",
        password: "str | None",
        key_pem: "str | None",
        cert_pem: "str | None",
        keepalive_s: int,
    ) -> Session:
        """Open an MQTT 5.0 session over verified TLS.

        Args:
            host: The gateway host.
            port: The gateway port.
            client_id: The MQTT client id.
            username: The token credential's username, or None.
            password: The token credential's password, or None.
            key_pem: A certificate credential's private key, or None.
            cert_pem: A certificate credential's certificate, or None.
            keepalive_s: The keep-alive interval.

        Returns:
            The open session.

        Raises:
            ShortOfMemoryError: The board hasn't the memory for TLS.
            OSError: The gateway is unreachable, its certificate doesn't verify, or it refused
                the connection.
        """
        sock, stream = self._dial(host, port, key_pem, cert_pem)
        session = Session(stream, sock, self._timeout_s, keepalive_s, self._now, self._commands)
        try:
            session.connect(client_id, username, password)
        except OSError as err:
            session.abandon()
            short = _short_of_memory(err)
            if short is not None:
                raise short from err
            raise
        return session


class FlashStore:
    """The credential as a JSON file on the board's flash, replaced atomically.

    A save writes a temporary file and renames it over the old one, which LittleFS (the Pico's
    filesystem) does atomically: power lost mid-save leaves the previous credential in place.
    """

    def __init__(self, path: str = DEFAULT_STORE_PATH) -> None:
        """Choose the file.

        Args:
            path: Where the credential lives.
        """
        self._path = path
        self._temp = path + ".tmp"

    def load(self) -> "dict[str, object] | None":
        """The stored credential.

        Returns:
            The credential, or None when nothing is stored yet.

        Raises:
            CredentialError: The file isn't a JSON object.
        """
        try:
            with open(self._path) as file:
                text = file.read()
        except OSError:
            return None
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise CredentialError(f"the stored credential at {self._path} is unreadable")
        return data  # pyright: ignore[reportUnknownVariableType] -- JSON

    def save(self, credential: "dict[str, object]") -> None:
        """Replace the stored credential.

        Args:
            credential: The credential, as `Credential.to_dict()` makes it.
        """
        with open(self._temp, "w") as file:
            file.write(json.dumps(credential))
        os.rename(self._temp, self._path)

    def clear(self) -> None:
        """Remove the stored credential, and any half-written one."""
        for path in (self._path, self._temp):
            try:  # noqa: SIM105 -- MicroPython has no contextlib
                os.remove(path)
            except OSError:
                pass
