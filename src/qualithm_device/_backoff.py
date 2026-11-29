"""Reconnect backoff: exponential growth with full jitter, as device-sdk-js waits.

A fleet the gateway refuses spreads its retries out instead of retrying in lockstep.
"""

#: The longest wait between reconnect attempts.
RECONNECT_CAP_MS = 30_000
#: The shortest wait, so a zero draw never hot-loops.
RECONNECT_FLOOR_MS = 100
#: The least wait after the gateway refuses the device, so a team at its limit isn't hammered.
REFUSED_FLOOR_MS = 60_000
#: The longest wait after the gateway refuses the device.
REFUSED_CAP_MS = 300_000

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable


def reconnect_delay(
    attempt: int,
    base_ms: int = 1000,
    cap_ms: int = RECONNECT_CAP_MS,
    random: "Callable[[], float] | None" = None,
) -> int:
    """The wait before the next reconnect after `attempt` consecutive failures.

    A uniform draw from `[0, min(cap, base * 2 ** (attempt - 1)))`, at least the floor. Reset the
    attempt count once a connect is accepted.

    Args:
        attempt: Consecutive failed attempts so far, 1 for the first.
        base_ms: The ceiling of the first wait.
        cap_ms: The largest ceiling.
        random: A source of uniform draws in `[0, 1)`; the `random` module's by default.

    Returns:
        The wait, in milliseconds.
    """
    if random is None:
        import random as stdlib  # noqa: PLC0415 -- only when no source is given

        random = stdlib.random
    ceiling = min(cap_ms, base_ms * 2 ** max(0, attempt - 1))
    return max(RECONNECT_FLOOR_MS, int(random() * ceiling))


def refused_delay(attempt: int, random: "Callable[[], float] | None" = None) -> int:
    """The wait before retrying after `attempt` consecutive refusals (MQTT 3.1.1 code 5).

    At least `REFUSED_FLOOR_MS`, plus `reconnect_delay`'s jittered growth, at most
    `REFUSED_CAP_MS` in all.

    Args:
        attempt: Consecutive refusals so far, 1 for the first.
        random: A source of uniform draws in `[0, 1)`; the `random` module's by default.

    Returns:
        The wait, in milliseconds.
    """
    return REFUSED_FLOOR_MS + reconnect_delay(
        attempt,
        base_ms=REFUSED_FLOOR_MS,
        cap_ms=REFUSED_CAP_MS - REFUSED_FLOOR_MS,
        random=random,
    )
