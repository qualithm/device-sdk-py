"""A host fake of micropython-lib's `ssd1306`: a display that keeps the lines it shows."""


class SSD1306_I2C:  # noqa: N801 -- the driver's own name
    """A display that keeps the text drawn since it was last cleared."""

    def __init__(self, width, height, i2c):
        self.size = (width, height)
        self.drawn = []
        self.shown = []

    def fill(self, colour):
        self.drawn = []

    def text(self, line, x, y):
        self.drawn.append(line)

    def show(self):
        self.shown = list(self.drawn)
