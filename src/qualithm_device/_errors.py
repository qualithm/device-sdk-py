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


class ReturnError(QualithmDeviceError):
    """Asking to reconnect with an ended credential failed.

    Attributes:
        status: The HTTP status the endpoint returned, or None when it wasn't reached. 401 means
            the credential can never reconnect, and 409 that it still works or can't reconnect
            for now.
    """

    def __init__(self, message: str, status: "int | None" = None) -> None:
        """Record the message and status."""
        super().__init__(message)
        self.status = status


class CredentialError(QualithmDeviceError):
    """The stored credential is missing or malformed, or has ended and can't reconnect."""


class GatewayError(QualithmDeviceError):
    """The device couldn't open or use its session with the gateway."""


class GatewayUnavailableError(OSError):
    """The gateway refused the session because another gateway serves the device.

    Renewing the credential names the gateway the device belongs on now. A transport raises it from
    `open()`; the SDK turns it into a `GatewayError` when no other gateway answers.
    """


#: Why a gateway refuses a device as not authorized.
REFUSED_CAUSES = "its credential is wrong or expired, or it is parked"


class SessionRefusedError(OSError):
    """The gateway refused the device's session: not authorized, or its team is at its plan's limit.

    A transport raises it from `open()`; the SDK turns it into a `GatewayRefusedError`. The
    refusal can clear on its own, as when a connected-device slot frees, so a board retries it.
    """


class GatewayRefusedError(GatewayError):
    """The gateway refused the device: not authorized, or its team is at its plan's limit."""


class ShortOfMemoryError(OSError):
    """The board hadn't the memory for a TLS connection.

    A transport raises it; the SDK turns it into a `LowMemoryError`. An `OSError`, so a device that
    is already running retries it like any other dropped connection.
    """


class LowMemoryError(QualithmDeviceError):
    """The board hasn't enough free memory for TLS, so it can't claim or connect.

    Retrying doesn't help until the program uses less: import fewer modules, or keep less in memory.
    """


class PublishRefusedError(QualithmDeviceError):
    """The gateway answered a publish with a failure, and the session stays open.

    A transport raises it from `publish()`; the SDK keeps the last one in `Device.reading_refusal`.

    Attributes:
        code: The MQTT 5.0 reason code.
        reason: The gateway's reason, or an empty string when it gave none.
    """

    def __init__(self, code: int, reason: str) -> None:
        """Record the code and reason."""
        super().__init__(
            "the gateway refused the publish (code 0x%02x%s)" % (code, reason and ": " + reason)
        )
        self.code = code
        self.reason = reason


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
