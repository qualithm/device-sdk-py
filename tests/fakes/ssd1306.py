"""A host fake of micropython-lib's `ssd1306`: a display that keeps the lines it shows."""


class SSD1306_I2C:  # noqa: N801 -- the driver's own name
    """A display that keeps the text drawn since it was last cleared."""

    #: What the screen shows, kept outside the driver as the real screen is.
    shown = []  # noqa: RUF012 -- state a test reads

    def __init__(self, width, height, i2c, addr=0x3C):
        # The driver starts the display and clears it here.
        i2c.writeto(addr, b"\x80\xae")
        self.drawn = []
        self.show()

    def fill(self, colour):
        self.drawn = []

    def text(self, line, x, y):
        self.drawn.append(line)

    def show(self):
        SSD1306_I2C.shown = list(self.drawn)
