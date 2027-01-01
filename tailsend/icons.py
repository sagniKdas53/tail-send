"""The comet, in every colour it needs.

The tray pulses from green to another colour and back. Each step is a small SVG, drawn here
from one template, so a new colour is one line in COLOURS.
"""
import math
import os
import sys

from . import core

STEPS = 8
# The gradient from the head to the tips of the tail.
COLOURS = {
    "on": ("#b6f7a1", "#34d178", "#0c9f6e"),
    "off": ("#a9afb6", "#7d8590", "#5b626b"),
    "ping": ("#f3c1ff", "#b45cf5", "#7a35f0"),
    "receive": ("#8fe3ff", "#2f9dfb", "#4f5ff7"),
    "send": ("#ffe98a", "#ffb01f", "#ff7a1a"),
}
PULSES = ("ping", "receive", "send")
TEMPLATE = """<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">
  <defs>
    <linearGradient id="tail" x1="48" y1="16" x2="8" y2="60" gradientUnits="userSpaceOnUse">
      <stop offset="0" stop-color="{0}"/>
      <stop offset=".55" stop-color="{1}"/>
      <stop offset="1" stop-color="{2}"/>
    </linearGradient>
  </defs>
  <path fill="url(#tail)" d="M34.4 7.2C20 18 7 32 3 56 10 44 17 36.5 28 33.5 21 40 17 49 16 62 24 48 36.9 \
41.5 51.2 34.3A16 16 0 1 0 34.4 7.2z"/>
  <circle cx="44" cy="20" r="8.5" fill="{3}"/>
</svg>
"""


def _cbrt(x):  # math.cbrt needs Python 3.11
    return x ** (1 / 3)


def _to_lab(colour):
    """sRGB to OKLab, where halfway between two colours also looks halfway."""
    rgb = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb)
    l = _cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b)
    m = _cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b)
    s = _cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b)
    return (0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s,
            1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s,
            0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s)


def _from_lab(light, a, b):
    l = (light + 0.3963377774 * a + 0.2158037573 * b) ** 3
    m = (light - 0.1055613458 * a - 0.0638541728 * b) ** 3
    s = (light - 0.0894841775 * a - 1.2914855480 * b) ** 3
    rgb = (4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
           -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
           -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s)
    out = (12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055 for c in rgb)
    return "#" + "".join(f"{round(min(1, max(0, c)) * 255):02x}" for c in out)


def blend(start, end, amount):
    """Green and purple meet in a dull grey, so the middle is made lighter: a glint, not a smudge."""
    first, last = _to_lab(start), _to_lab(end)
    light, a, b = (x + (y - x) * amount for x, y in zip(first, last))
    lost = math.hypot(*first[1:]) * (1 - amount) + math.hypot(*last[1:]) * amount - math.hypot(a, b)
    return _from_lab(min(0.97, light + lost * 0.9), a, b)


def draw(colour, step=STEPS):
    """step 0 is the resting green, STEPS is the full colour."""
    amount = (1 - math.cos(math.pi * step / STEPS)) / 2
    stops = [blend(x, y, amount) for x, y in zip(COLOURS["on"], COLOURS[colour])]
    return TEMPLATE.format(*stops, "#d5d9dd" if colour == "off" else "#ffffff")


def pulse(colour):
    """The names of the frames of one pulse, starting just after the resting green."""
    up = [f"tail-send-{colour}-{step}" for step in range(1, STEPS + 1)]
    return up + up[-2::-1] + ["tail-send-on"]


def write_all(folder):
    os.makedirs(folder, exist_ok=True)
    drawings = {"on": draw("on"), "off": draw("off")}
    drawings.update({f"{c}-{step}": draw(c, step) for c in PULSES for step in range(1, STEPS + 1)})
    for name, text in drawings.items():
        target = os.path.join(folder, f"tail-send-{name}.svg")
        # Rewriting a file in place goes unnoticed by panels that remember icons. Replacing it doesn't.
        with open(target + ".new", "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(target + ".new", target)


def folder():
    """Where the drawings are. The installer makes them; a copy run from its repo makes its own."""
    installed = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "icons")
    if os.path.exists(os.path.join(installed, f"tail-send-send-{STEPS}.svg")):
        return installed
    made = os.path.join(core.cache_dir(), "icons")
    write_all(made)
    return made


def set_window_icon(window):
    try:
        window.set_icon_from_file(os.path.join(folder(), "tail-send-on.svg"))
    except Exception as err:  # pylint: disable=broad-except
        print(f"no window icon: {err}")  # never worth failing to open for


if __name__ == "__main__":
    write_all(sys.argv[1])
