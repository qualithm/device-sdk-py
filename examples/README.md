# Examples

Runnable examples demonstrating qualithm_device usage.

## Running Examples

```bash
uv run python examples/custom_adapters.py
```

`qwiic_kit.py` runs on a Pico 2 W or an ESP32 instead. Wire the first module to the board: red to
3V3, black to GND, blue to GPIO 4 and yellow to GPIO 5, then chain the rest. Set `SDA_PIN` and
`SCL_PIN` in the file if your board uses other pins. Install the display's driver, then run it on a
board that has the SDK and its setup file:

```bash
uvx mpremote mip install ssd1306
uvx mpremote run examples/qwiic_kit.py
```

Saved as `main.py`, it starts again after an error, so a board that boots before your Wi-Fi is back
still connects. When its device was deleted or its credential revoked, it prints the error and stops
at the prompt instead: run `qualithm deploy` to claim the board again.

It uses whichever of these modules it finds:

| Module                         | Sends                           | Takes                    | Driver                          |
| ------------------------------ | ------------------------------- | ------------------------ | ------------------------------- |
| SHT45 temperature and humidity | `temperature`, `humidity`       |                          | In the example                  |
| LIS3DH accelerometer           | `accel_x` to `accel_z`, `moves` |                          | In the example                  |
| SparkFun Qwiic Button          | `button_presses`                | `button_light`           | In the example                  |
| SSD1306 display, 128x32        |                                 | `message`, from its list | `ssd1306`, micropython-lib, MIT |

## Example Files

| Example                                  | Description                                                                     |
| ---------------------------------------- | ------------------------------------------------------------------------------- |
| [custom_adapters.py](custom_adapters.py) | The three adapters, written in memory, driving `connect()`                      |
| [qwiic_kit.py](qwiic_kit.py)             | Readings from a chain of Qwiic modules, and commands for a display and a button |
