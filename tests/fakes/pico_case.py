"""TestCases that swap the board modules `pico` and `esp32` reach for host fakes."""

import unittest

import esp32 as fake_esp32
import fake_gateway
import fake_gc
import fake_socket
import fake_time
import fake_tls
import machine
import network
import ntptime

from qualithm_device import _micropython, esp32, pico

# MicroPython has no tempfile.
STORE_PATH = "/tmp/qualithm-device-test-credential.json"  # noqa: S108


def http(status, body=b"", headers=b""):
    """The bytes of an HTTP/1.1 response with a Content-Length."""
    return b"HTTP/1.1 %d OK\r\n%sContent-Length: %d\r\n\r\n%s" % (status, headers, len(body), body)


class NetCase(unittest.TestCase):
    """Resets the network fakes and patches the shared transport's sockets, TLS and clock."""

    def setUp(self):
        for fake in (fake_gc, fake_socket, fake_time, fake_tls, fake_gateway):
            fake.reset()
        self._net = (_micropython.socket, _micropython.time, _micropython.tls, _micropython.gc)
        _micropython.socket = fake_socket
        _micropython.time = fake_time
        _micropython.tls = fake_tls
        _micropython.gc = fake_gc

    def tearDown(self):
        _micropython.socket, _micropython.time, _micropython.tls, _micropython.gc = self._net


class PicoCase(NetCase):
    """Resets every fake, and patches the modules the Unix port's own builtins would shadow."""

    def setUp(self):
        super().setUp()
        for fake in (network, ntptime):
            fake.reset()
        machine.reset()
        self._board = (pico.gc, pico.time)
        pico.gc = fake_gc
        pico.time = fake_time
        pico.FlashStore(STORE_PATH).clear()

    def tearDown(self):
        pico.gc, pico.time = self._board
        pico.FlashStore(STORE_PATH).clear()
        super().tearDown()


class Esp32Case(NetCase):
    """Resets every fake the `esp32` adapters reach, and patches the Unix port's own builtins."""

    def setUp(self):
        super().setUp()
        for fake in (network, ntptime, fake_esp32):
            fake.reset()
        self._board = (esp32.gc, esp32.time)
        esp32.gc = fake_gc
        esp32.time = fake_time
        esp32.FlashStore(STORE_PATH).clear()

    def tearDown(self):
        esp32.gc, esp32.time = self._board
        esp32.FlashStore(STORE_PATH).clear()
        super().tearDown()
