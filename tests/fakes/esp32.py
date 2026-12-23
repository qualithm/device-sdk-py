"""A host fake of MicroPython's `esp32`: the chip temperature and free heap a test sets."""

HEAP_DATA = 4

#: The whole degrees `mcu_temperature` reads.
temperature = 0
#: How many times it was read.
reads = 0
#: The free bytes of each ESP-IDF heap region.
idf_free = [200_000]


def idf_heap_info(capabilities):
    assert capabilities == HEAP_DATA
    return [(300_000, free, free, free) for free in idf_free]


def mcu_temperature():
    global reads  # noqa: PLW0603 -- module state a test scripts
    reads += 1
    return temperature


def reset():
    global idf_free, reads, temperature  # noqa: PLW0603 -- module state a test scripts
    idf_free = [200_000]
    reads = 0
    temperature = 0
