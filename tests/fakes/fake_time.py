"""A fake of MicroPython's `time`, patched over a board module's: a clock a test moves by hand."""

PERIOD = 1 << 30

ticks = 0
seconds = 1767225600
#: The year the port's clock counts from: 1970, or 2000 on MicroPython's `esp32` port.
epoch = 1970
#: Each sleep, in seconds.
slept = []
#: Called after each sleep, so a test can change the world while the board waits.
on_sleep = None


def ticks_ms():
    return ticks


def ticks_add(base, delta):
    return (base + delta) % PERIOD


def ticks_diff(end, start):
    return ((end - start + PERIOD // 2) % PERIOD) - PERIOD // 2


def sleep(s):
    global ticks, seconds  # noqa: PLW0603 -- module state a test scripts
    slept.append(s)
    seconds += s
    ticks = ticks_add(ticks, int(s * 1000))
    if on_sleep is not None:
        on_sleep()


def time():
    return seconds


def gmtime(secs):
    return (epoch, 1, 1, 0, 0, secs, 0, 0)


def reset():
    global ticks, seconds, epoch, on_sleep  # noqa: PLW0603 -- module state a test scripts
    ticks = 0
    seconds = 1767225600
    epoch = 1970
    on_sleep = None
    slept.clear()
