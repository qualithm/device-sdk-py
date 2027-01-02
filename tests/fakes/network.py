"""A host fake of MicroPython's `network`: a station interface that follows a scripted join."""

STA_IF = 0
STAT_IDLE = 0
STAT_CONNECTING = 1
STAT_GOT_IP = 3
STAT_CONNECT_FAIL = -1
STAT_NO_AP_FOUND = -2
STAT_WRONG_PASSWORD = -3
# The esp32 port's alone: the network's security mode is one the board can't join.
STAT_NO_AP_FOUND_W_COMPATIBLE_SECURITY = -4


class WLAN:
    """A station interface. `statuses` scripts each status() after connect(); the last repeats."""

    SEC_WPA3 = 0x01000004
    SEC_WPA2_WPA3 = 0x01400004

    statuses = [STAT_GOT_IP]  # noqa: RUF012 -- state a test scripts
    connected = False
    #: Whether the driver is joining by itself, when it refuses new settings, as an ESP32's does.
    joining = False
    rssi = -60
    mac = b"\x28\xcd\xc1\x00\x00\x01"
    instances = []  # noqa: RUF012 -- state a test scripts

    def __init__(self, interface):
        self.interface = interface
        self.is_active = False
        self.joined = None
        self.security = None
        self.joins = 0
        self._reads = 0
        WLAN.instances.append(self)

    def active(self, is_active):
        self.is_active = is_active

    def config(self, name):
        if name != "mac":
            raise ValueError("unknown config param")
        return WLAN.mac

    def disconnect(self):
        WLAN.joining = False

    def connect(self, ssid, password, security=None):
        if WLAN.joining:
            raise OSError("Wifi Internal State Error")
        self.joined = (ssid, password)
        self.joins += 1
        self.security = security

    def _current(self):
        if WLAN.connected:
            return STAT_GOT_IP
        if self.joined is None:
            return STAT_IDLE
        index = min(self._reads, len(WLAN.statuses) - 1)
        return WLAN.statuses[index]

    def isconnected(self):
        return self._current() == STAT_GOT_IP

    def status(self, param=None):
        if param == "rssi":
            return WLAN.rssi
        status = self._current()
        self._reads += 1
        return status


def reset():
    WLAN.statuses = [STAT_GOT_IP]
    WLAN.connected = False
    WLAN.joining = False
    WLAN.rssi = -60
    WLAN.instances = []
