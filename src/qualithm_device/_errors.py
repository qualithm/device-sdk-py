"""The SDK's exceptions, one base and one subclass per failure."""


class QualithmDeviceError(Exception):
    """Base of every error the SDK raises."""


class ClaimError(QualithmDeviceError):
    """The provisioning endpoint was unreachable or rejected the claim code.

    Attributes:
        status: The HTTP status the endpoint returned, or None when unreachable.
    """

    def __init__(self, message: str, status: "int | None" = None) -> None:
        """Record the message and status."""
        super().__init__(message)
        self.status = status


class EnrollError(QualithmDeviceError):
    """Certificate enrollment failed.

    Attributes:
        status: The HTTP status the endpoint returned, or None when it wasn't reached.
    """

    def __init__(self, message: str, status: "int | None" = None) -> None:
        """Record the message and status."""
        super().__init__(message)
        self.status = status


class RenewError(QualithmDeviceError):
    """Credential renewal failed.

    Attributes:
        status: The HTTP status the endpoint returned, or None when it wasn't reached.
    """

    def __init__(self, message: str, status: "int | None" = None) -> None:
        """Record the message and status."""
        super().__init__(message)
        self.status = status


class CredentialError(QualithmDeviceError):
    """The stored credential is missing, malformed or expired."""


class GatewayError(QualithmDeviceError):
    """The device couldn't open or use its session with the gateway."""


class GatewayUnavailableError(OSError):
    """The gateway refused the session as unavailable.

    That is how a gateway redirects an MQTT 3.1.1 client: renewing the credential names the gateway
    the device belongs on now. A transport raises it from `open()`; the SDK turns it into a
    `GatewayError` when no other gateway answers.
    """


#: Why a gateway refuses a device's session with MQTT 3.1.1 code 5, and what to do about it.
REFUSED_CAUSES = (
    "its credential is wrong or expired, it is parked, or its team is at its plan's"
    " connected-device limit: check Usage in the app"
)


class SessionRefusedError(OSError):
    """The gateway refused the device's session (MQTT 3.1.1 code 5).

    A transport raises it from `open()`; the SDK turns it into a `GatewayRefusedError`. The
    refusal can clear on its own, as when a connected-device slot frees, so a board retries it.
    """


class GatewayRefusedError(GatewayError):
    """The gateway refused the device: see `REFUSED_CAUSES` for why."""


class ShortOfMemoryError(OSError):
    """The board hadn't the memory for a TLS connection.

    A transport raises it; the SDK turns it into a `LowMemoryError`. An `OSError`, so a device that
    is already running retries it like any other dropped connection.
    """


class LowMemoryError(QualithmDeviceError):
    """The board hasn't enough free memory for TLS, so it can't claim or connect.

    Retrying doesn't help until the program uses less: import fewer modules, or keep less in memory.
    """


class TopicError(QualithmDeviceError):
    """A topic, capability key or command payload breaks the wire grammar."""


class CapabilityError(QualithmDeviceError):
    """A capability declaration is missing, empty or invalid, or a command targets a sensor."""


class PayloadTooLargeError(QualithmDeviceError):
    """A publish exceeds the payload ceiling the gateway advertised.

    Attributes:
        max_bytes: The ceiling, in bytes.
        actual_bytes: The refused payload's size, in bytes.
    """

    def __init__(self, max_bytes: int, actual_bytes: int) -> None:
        """Record both sizes."""
        super().__init__(
            f"payload of {actual_bytes} bytes exceeds the gateway's {max_bytes}-byte limit"
        )
        self.max_bytes = max_bytes
        self.actual_bytes = actual_bytes


class TooManyMetricsError(QualithmDeviceError):
    """A reading carries more metrics than one event holds.

    Attributes:
        max_metrics: The most metrics one reading may carry.
        actual_metrics: How many the refused reading carried.
    """

    def __init__(self, max_metrics: int, actual_metrics: int) -> None:
        """Record both counts."""
        super().__init__(
            f"reading of {actual_metrics} metrics exceeds the {max_metrics}-metric limit"
        )
        self.max_metrics = max_metrics
        self.actual_metrics = actual_metrics
