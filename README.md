# Device SDK

[![CI](https://github.com/qualithm/device-sdk-py/actions/workflows/ci.yaml/badge.svg)](https://github.com/qualithm/device-sdk-py/actions/workflows/ci.yaml)
[![codecov](https://codecov.io/gh/qualithm/device-sdk-py/graph/badge.svg)](https://codecov.io/gh/qualithm/device-sdk-py)
[![Release](https://img.shields.io/github/v/release/qualithm/device-sdk-py?display_name=tag&sort=semver)](https://github.com/qualithm/device-sdk-py/releases/latest)

Device SDK for MicroPython and Python devices connecting to Qualithm. One `connect()` call claims
the device once, stores its credential, renews it before it expires, opens its gateway session, and
declares what the device can do.

<!-- hub:about:start -->

[Qualithm](https://qualithm.com) connects what you build, secures it and keeps it running, from
prototype to production. To build with it, start from the [docs](https://docs.qualithm.com).

<!-- hub:about:end -->

<!-- hub:claims:start -->

<!-- hub:claims:end -->

## Features

- **Claim once.** The single-use claim code is exchanged on first boot; every later boot loads the
  stored credential.
- **Renewed every day.** A token or certificate credential renews daily, at the API of the device's
  zone, so a device that was off for up to about four weeks reconnects by itself. A failed renewal
  keeps the device on its current credential.
- **A session that stays up.** A renewal reopens the session on the new credential, and a dropped
  session reconnects with backoff, so the main loop has no reconnect code.
- **Every reading acknowledged.** The gateway answers each one. A reading it can't take yet is sent
  again.
- **Readings kept while offline.** A device that loses its connection goes on taking readings, then
  sends the ones it kept once it is back.
- **Capabilities declared on every connect.** Dashboards and automations list what a device
  declares, so every device declares at least one capability.
- **Certificate enrollment.** A token credential upgrades to an mTLS certificate.
- **The gateway's subject grammar.** Device-relative topics, capability commands and readings are
  checked before they go on the wire.
- **Board-agnostic.** The core runs on MicroPython and CPython. It reaches the network, crypto and
  storage only through three small adapters the board supplies.
- **Pico 2 W and ESP32 adapters included.** `qualithm_device.pico` and `qualithm_device.esp32` join
  Wi-Fi, verify every TLS certificate, and store the credential in flash.

## Installation

On a board running MicroPython 1.29.0:

```python
import mip

mip.install("github:qualithm/device-sdk-py")
```

On CPython:

```bash
uv add "qualithm-device @ git+https://github.com/qualithm/device-sdk-py"
```

## Run it on a Pico 2 W

You need a Pico 2 W, a USB cable, a 2.4 GHz Wi-Fi network, and a claim code: the single-use code the
platform gives you when you add a device.

1. Flash MicroPython 1.29.0: hold BOOTSEL while plugging the board in, then copy the Pico 2 W `.uf2`
   from [micropython.org/download/RPI_PICO2_W](https://micropython.org/download/RPI_PICO2_W/) onto
   the `RP2350` drive that appears.
2. Join Wi-Fi and install the SDK with
   [mpremote](https://docs.micropython.org/en/latest/reference/mpremote.html):

   ```bash
   uvx mpremote exec "import network; w = network.WLAN(network.STA_IF); w.active(True); w.connect('<your-ssid>', '<your-password>')"
   uvx mpremote exec "import mip; mip.install('github:qualithm/device-sdk-py')"
   ```

3. Write the setup file the board reads on boot, with your network and claim code filled in:

   ```bash
   uvx mpremote exec "import json; open('/qualithm-setup.json', 'w').write(json.dumps({'provisioningUrl': 'https://api.qualithm.com', 'wifi': {'ssid': '<your-ssid>', 'passphrase': '<your-password>'}, 'claimCode': '<your-claim-code>'}))"
   ```

4. Save this as `main.py`:

   ```python
   import time

   from qualithm_device import pico

   device = pico.start()
   while True:
       device.publish_reading(pico.system_info())
       device.poll()
       device.renew_if_due()
       time.sleep(60)
   ```

5. Copy it to the board and reset it:

   ```bash
   uvx mpremote cp main.py :main.py + reset
   ```

`pico.start` joins the network in `/qualithm-setup.json` and connects. On first boot the board
claims itself, stores its credential in flash, and removes the spent claim code from the setup file;
on a later boot it reuses the stored credential. Every minute it sends its uptime, free memory, chip
temperature, Wi-Fi signal strength and firmware version. `pico.start` declares each of these as a
sensor, so they appear on a dashboard.

The board's LED shows where it is:

| LED                                  | State                                       |
| ------------------------------------ | ------------------------------------------- |
| Slow pulse, one second on, one off   | Joining Wi-Fi and reaching the gateway      |
| Q in Morse (long, long, short, long) | Just claimed                                |
| Steady                               | Connected                                   |
| Fast flash, twice a second           | Needs attention: read the error on the REPL |
| Off                                  | Not running, or unpowered                   |

A board the gateway refuses flashes for attention, waits at least a minute, then pulses
and tries again until the gateway accepts it: check Usage in the app for the team's
connected-device limit or a parked device. A board that was away so long that its credential
expired also waits, until someone on the team allows it to reconnect. When its device was deleted, or its credential revoked,
the board stops with a `CredentialError` after a few minutes. Delete the device in the app if it's
still there, then run `qualithm deploy` to claim the board again as a new device.

Pass `light=None` to leave the LED to your own code. To show your own state later, pass a
`pico.StatusLight()` as `light` and call its `show()` with one of `ui.LIGHT_STEPS`.

To pass the details in code instead, call `pico.join_wifi(ssid, password)` and then
`pico.connect(provisioning_url, claim_code=...)`.

`join_wifi` sets the clock from NTP, since the board checks each server's certificate and its dates.
A Pico connects with a token credential: it has no on-board key generation for a certificate.

## Run it on an ESP32

You need an ESP32-S3, ESP32-C3 or ESP32-C6 board, a USB cable, a 2.4 GHz Wi-Fi network, and a claim
code. The reference boards are the M5Stack AtomS3 Lite (S3), Stamp C3 (C3) and NanoC6 (C6).

1. Download MicroPython 1.29.0 for your chip:
   [ESP32_GENERIC_S3](https://micropython.org/download/ESP32_GENERIC_S3/) or
   [ESP32_GENERIC_C6](https://micropython.org/download/ESP32_GENERIC_C6/). On an ESP32-C3, download
   the [Qualithm image](https://github.com/qualithm/micropython-firmware/releases/latest) for the C3
   instead: it has the SDK built in, which leaves the C3 enough memory for TLS. Flash it with
   [esptool](https://docs.espressif.com/projects/esptool/), naming the chip (`esp32s3`, `esp32c3` or
   `esp32c6`) and the `.bin` you downloaded:

   ```bash
   uvx esptool --chip <your-chip> erase-flash
   uvx esptool --chip <your-chip> write-flash 0 <your-firmware>.bin
   ```

   If esptool can't connect, hold the board's boot button while you plug it in, then run it again.

2. Join Wi-Fi, install the SDK and write the setup file, as steps 2 and 3 of the Pico 2 W guide do.
   On the C3's Qualithm image, skip installing the SDK.

3. Save this as `main.py`, copy it to the board and reset it:

   ```python
   import time

   from qualithm_device import esp32

   device = esp32.start()
   while True:
       device.publish_reading(esp32.system_info())
       device.poll()
       device.renew_if_due()
       time.sleep(60)
   ```

   ```bash
   uvx mpremote cp main.py :main.py + reset
   ```

`esp32.start` reads the same setup file and sends the same readings as `pico.start`. It joins WPA2
and WPA3 Personal networks. It leaves the board's LEDs alone: pass a `pico.StatusLight` on a
single-colour LED's pin as `light` to show the states in the Pico 2 W's table.

The ESP32-C3 has the least memory of the three. TLS on the C3 needs `main.py`'s imports to leave
less than 72 KB of the Python heap in use, about 30 KB of your own compiled code on the Qualithm
image. `qualithm deploy` warns with `tls_memory_low` when a program goes over. Leave room for the
readings kept while offline too, up to 8 KB by default. The C3 can't run
Bluetooth while Wi-Fi and TLS are on, so turn Bluetooth off before you join Wi-Fi. For a larger
program, or Bluetooth alongside Wi-Fi, use an ESP32-S3 or ESP32-C6.

`from qualithm_device import board` picks `pico`, `esp32` or `virtual` for wherever the code runs,
so one `main.py` runs on each.

## Run it as a virtual device

A virtual device runs your project on MicroPython's Unix port on your computer, with no board. It
claims, connects and reports as a Pico does, and counts as a device on your plan. You need a claim
code.

1. Install MicroPython 1.29.0 and the SDK:

   ```bash
   brew install micropython
   micropython -m mip install github:qualithm/device-sdk-py
   ```

2. Write the setup file in your project's directory, with your claim code filled in:

   ```bash
   echo '{"provisioningUrl": "https://api.qualithm.com", "claimCode": "<your-claim-code>"}' > qualithm-setup.json
   ```

3. Save this as `main.py`. It runs unchanged on a Pico 2 W:

   ```python
   import time

   from qualithm_device import board

   device = board.start()
   while True:
       device.publish_reading(board.system_info())
       device.poll()
       device.renew_if_due()
       time.sleep(60)
   ```

4. Run it:

   ```bash
   micropython main.py
   ```

`board.start` uses the `pico` adapters on a Pico, the `esp32` adapters on an ESP32 and the `virtual`
adapters anywhere else. The virtual device tells the platform it is virtual when it claims. It
stores its credential in `qualithm-credential.json`, next to the setup file, readable only by your
user account. On Windows, anyone who can read that directory can read the credential. Every minute it sends its uptime, free memory, firmware
version and a stand-in chip temperature that swings around 25 °C.

## Quick Start

```python
from qualithm_device import connect

device = connect(
    "https://api.qualithm.com",
    transport=transport,  # the board's HTTPS and MQTT clients
    store=store,  # where the credential persists
    capabilities=[
        {"key": "temperature", "type": "sensor", "metric": "temperature", "unit": "celsius"},
    ],
    claim_code="<your-claim-code>",
)
device.publish_reading({"temperature": 21.4})
```

`transport` and `store` are the board's adapters, described under Usage.

`publish_reading` sends to `telemetry`. `device.publish(topic, payload)` takes only the topics the
gateway accepts, `telemetry` or a `command/<key>` response, and raises `TopicError` for any other.

## Usage

### Adapters

The core holds the protocol; the board supplies three adapters, typed in
`qualithm_device.interfaces`:

| Adapter     | Methods                                                        |
| ----------- | -------------------------------------------------------------- |
| `transport` | `request(method, url, headers, body)` and `open(...)`          |
| `crypto`    | `generate_csr(device_id)` and `sign(private_key_pem, message)` |
| `store`     | `load()`, `save(credential)` and `clear()`                     |

`qualithm_device.pico` holds the Pico 2 W and Pico W adapters: `Transport`, `FlashStore`,
`join_wifi` and `system_info`, and `connect`, which uses them and declares `system_info`'s sensors.
`qualithm_device.esp32` holds the same for an ESP32-S3, C3 or C6.

`transport.open` returns a session with `publish`, `subscribe`, `poll`, `close` and
`max_packet_size`. `crypto` is needed only for a certificate credential.

### Capabilities

Every device declares its capabilities at `connect()`: at least one, each with a unique `key`.
`connect()` raises `CapabilityError` for a missing, empty or invalid list, before it claims. Each
connect publishes the declarations to the reserved `capabilities` topic. Dashboards and automations
list only what a device declares.

| `type`    | Fields                                   | Commands carry      |
| --------- | ---------------------------------------- | ------------------- |
| `sensor`  | `metric`, optional `unit`                | nothing (read-only) |
| `onoff`   | none                                     | `True` or `False`   |
| `range`   | `min`, `max`, optional `step` and `unit` | a number            |
| `enum`    | `options`, at least one string           | one of the options  |
| `trigger` | none                                     | `None`              |

A sensor's `metric` names the reading it reports, as `publish_reading` sends it: 1 to 64 letters,
digits, `_`, `.` or `-`. On a Pico, pass your own sensors to `pico.connect` and it declares them
after the board's:

```python
device = pico.connect(
    "https://api.qualithm.com",
    claim_code="<your-claim-code>",
    capabilities=[
        {"key": "soil_moisture", "type": "sensor", "metric": "soil_moisture", "unit": "percent"},
    ],
)
device.publish_reading({"soil_moisture": 41.5})
```

`device.declare_capabilities([...])` replaces the set and publishes it at once. The next `connect()`
publishes the list passed to it.

### Commands

```python
device.on_command("power", lambda value: print("power", value))
while True:
    for topic, payload in device.poll():
        print(topic, payload)
```

A handler gets the command's value, or `None` for a trigger. Declare the key as a control first: an
invalid key or a sensor's key raises `CapabilityError`. A command whose value doesn't fit the
declaration (out of range, not a declared option, or the wrong type) skips the handler and comes
back from `poll()` with the other messages.

`poll()` acknowledges each command as it hands it over, so call it often: the platform shows a
command as sent once it is acknowledged. A command the platform sends again after a dropped
connection is handled once.

### Renewal and reconnecting

Call `device.renew_if_due()` from the main loop. It renews the credential once it is a day old, plus
up to three hours so a fleet doesn't renew together. A credential that lives less than about a day
and a half renews two thirds of the way through its lifetime instead. The renewed credential is
stored and read back, then the session reopens on it. The old one works until then: if the gateway
refuses the renewed one the first time, the device goes back to the old one and renews again later.

On a board, each renewal also sends the chip's ID. The platform keeps only a keyed hash of the latest
one, to help you identify a device that returns after a long time offline. It is deleted with the
device.

A device that starts late connects first, then renews within three hours. Once two thirds of the
credential's lifetime have passed, it renews before it connects.

When the session drops, the next call reconnects, then
declares the capabilities, subscribes to its topics again and sends the readings it kept. The loop
needs no reconnect code of its own.

While the gateway is out of reach, the loop keeps running:

- `publish_reading()` keeps each reading in memory. After the reconnect they go out oldest first, in
  batches of up to 100, before any new reading.
- `poll()` returns an empty list.
- `publish()`, `subscribe()` and a first `on_command()` raise `GatewayError`. Only readings are
  kept.

Each call makes at most one attempt to reconnect, and only once `reconnect_delay(attempt)`
milliseconds have passed since the last one failed, or `refused_delay(attempt)` after a refusal.

Kept readings take up to 8 KB, about 40 minutes of `system_info()` at one a minute. When that is
full, or the board runs short of memory as it reconnects, the oldest are dropped. Set `buffer_bytes`
on `connect()` or `start()` to keep more or fewer. They are lost if the board restarts.
`buffer_bytes=0` keeps none: each call then waits until the gateway accepts the device again, and a
reading refused for now raises `GatewayError`.

`publish_reading()` waits for the gateway's answer, up to 10 seconds when Wi-Fi goes without warning.
A reading with no answer is kept, then sent again under the same id. The gateway stores it once when
that is soon after, and may store it twice after a longer outage.

The gateway can refuse a reading, and `device.reading_refusal` then says why until one is stored:

- When the gateway is busy, or the device or its team is over a rate limit, the reading is kept and
  sent again after a wait.
- When the team has used its month's events, the reading and every kept one are dropped. Later
  readings are stored once the month resets or the team moves to a larger plan.
- When the reading itself is invalid, it is dropped.

Renewals go to the API of the device's zone. The platform names it at claim and at each renewal,
and the SDK stores it with the credential. A credential without one, such as one an earlier SDK
version stored, renews at the provisioning URL passed to `connect()`. When a renewal at the zone's
API gets no HTTP response or a server error (5xx), as when its host doesn't resolve or its edge
can't reach the zone, the SDK tries it once more at the provisioning URL. Any other HTTP error ends
the attempt. The stored API wins over the provisioning URL, so to move a claimed device to another
environment, claim it again.

When a gateway answers that it is unavailable, the device may belong on another gateway. The SDK
renews early to learn which, then connects there. Right after a claim, it renews at once. Otherwise
it waits until the credential is 15 minutes old. Each early renewal is stored, so the wait holds
across restarts. A device reconnecting on its own also waits 15 minutes after an early renewal that
failed. A new `connect()` call doesn't know about that failure.

A gateway that keeps refusing the device doesn't say why, so the SDK asks the platform. When the
credential has expired or was replaced, the device asks to reconnect. Someone on its team then
allows or refuses it. Meanwhile it goes on trying, and keeps its readings in memory as it
does offline. `device.refusal` says that it is waiting. Once it is allowed, it stores its new
credential and connects. It keeps its request across restarts. The device's own clock never decides
this.

When the device was deleted or its credential revoked, the SDK raises `CredentialError`: claim the
device again. A device with a certificate needs `crypto` to ask.

On a board, `pico.connect` and `esp32.connect` keep trying while they wait, and so does
`virtual.connect` on a computer. `connect()` itself raises `GatewayRefusedError` instead.

### Error Handling

Every error subclasses `QualithmDeviceError`:

| Error                  | Raised when                                                                         |
| ---------------------- | ----------------------------------------------------------------------------------- |
| `CapabilityError`      | a capability is missing or invalid, or a command key is invalid or a sensor         |
| `ClaimError`           | the claim endpoint is unreachable or rejects the code                               |
| `CredentialError`      | there's no credential or claim code, or the device was deleted or revoked           |
| `EnrollError`          | certificate enrollment fails                                                        |
| `RenewError`           | renewal fails; kept in `device.renew_error`, never raised by `connect`              |
| `GatewayError`         | no broker is known, the session is refused, or the device is offline                |
| `GatewayRefusedError`  | a `GatewayError` for a refusal, saying why; a reconnect keeps it in `refusal`       |
| `LowMemoryError`       | an ESP32 hasn't enough free memory for TLS: make the program use less               |
| `PublishRefusedError`  | never by a `Device`: a refused reading's code and reason, kept in `reading_refusal` |
| `TopicError`           | a topic, command payload or reading breaks the grammar                              |
| `PayloadTooLargeError` | a payload exceeds the ceiling the gateway advertised                                |
| `TooManyMetricsError`  | a reading carries more than 64 metrics, the most one event holds                    |

## API Reference

The public API is what `src/qualithm_device/__init__.py` exports, documented in its docstrings:

```bash
uv run python -m pydoc qualithm_device
```

## Examples

See the [`examples/`](examples/) directory:

| Example                                             | Description                                                |
| --------------------------------------------------- | ---------------------------------------------------------- |
| [`custom_adapters.py`](examples/custom_adapters.py) | The three adapters, written in memory, driving `connect()` |

```bash
uv run python examples/custom_adapters.py
```

## Development

### Prerequisites

- [uv](https://docs.astral.sh/uv/), which installs the Python this project needs
- `git`, `make` and a C compiler, to build the pinned MicroPython Unix port and `mpy-cross` once

### Setup

```bash
uv sync
git config core.hooksPath .githooks
```

### Testing

`tests/` runs on CPython under coverage and on MicroPython's Unix port; `tests_cpython/` runs on
CPython only. The pre-commit hook runs both, as CI does:

```bash
uv run --no-project --with pyyaml env -u VIRTUAL_ENV python .claude/checks/ci-jobs.py --skip-ci-only lint typecheck coverage micropython
```

### Releasing

Set the same `version` in `pyproject.toml` and `package.json`, rewrite the manifest, and commit:

```bash
python3 .github/micropython-package manifest
```

Merging the version to `main` tags it, and the tag creates the GitHub Release `mip` installs from.

## Minimum Supported Python Version

Python 3.11, as `requires-python` in `pyproject.toml` declares.

## Supported MicroPython Version

MicroPython 1.29.0, the version CI pins for the Unix port, `mpy-cross` and the board stubs.

## Support

<!-- hub:support:start -->

For help, email [support@qualithm.com](mailto:support@qualithm.com). Report a vulnerability
privately, with
[the report form](https://github.com/qualithm/device-sdk-py/security/advisories/new).

<!-- hub:support:end -->

## License

Apache-2.0

<!-- hub:licence:start -->

The licence covers this SDK's code. Using Qualithm itself is covered by the
[Terms of Service](https://qualithm.com/legal/terms) and the
[Privacy Policy](https://qualithm.com/legal/privacy).

<!-- hub:licence:end -->
