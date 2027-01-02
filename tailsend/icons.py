"""The night sky in the panel.

At rest the icon is Orion, used as a gauge: the more of your devices are online, the more
of its stars are lit, and it glows when all of them are. Files are comets. An incoming one falls
towards the star at the lower left, an outgoing one leaves from there. Every frame is
a small SVG drawn here from a few numbers.
"""
import math
import os
import sys

from . import core

# Orion on a 64 x 64 canvas, straightened a little so that it looks balanced in a small icon: x, y and
# size. They light up in this order, from the feet (Saiph, Rigel) over the belt (Alnitak, Alnilam,
# Mintaka) to the shoulders (Betelgeuse, Bellatrix).
STARS = ((17, 56, 5.4), (50, 53, 6.0), (25, 35, 4.4), (32, 32, 4.4), (39, 29, 4.4), (15, 9, 6.0), (47, 11, 5.2))
LINES = ((0, 1), (0, 2), (1, 4), (2, 3), (3, 4), (2, 5), (4, 6), (5, 6))
HOME = STARS[0]
LIT, LINE = "#c4f8b4", "#34d178"
DIM = "#7d8590"
PURPLE = "#c77dff"
# The comet's gradient, from its head to the end of its tail.
COMETS = {"receive": ("#a6e9ff", "#2f9dfb", "#4f5ff7"), "send": ("#ffe98a", "#ffb01f", "#ff7a1a")}
PREFIX = "tail-send-"  # so that no icon theme has the same names
FRAMES = {"ping": 10, "receive": 12, "send": 12}

_SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">{}</svg>\n'
# Drawn flying to the upper right, with its head at 44, 20.
_COMET = """<defs><linearGradient id="t" x1="48" y1="16" x2="6" y2="60" gradientUnits="userSpaceOnUse">\
<stop offset="0" stop-color="{0}"/><stop offset=".5" stop-color="{1}"/>\
<stop offset="1" stop-color="{2}" stop-opacity=".25"/></linearGradient></defs>\
<g transform="{3}"><path fill="url(#t)" d="M34.4 7.2C20 18 7 32 3 56 10 44 17 36.5 28 33.5 21 40 17 49 16 62 \
24 48 36.9 41.5 51.2 34.3A16 16 0 1 0 34.4 7.2z"/><circle cx="44" cy="20" r="8.5" fill="#fff"/></g>"""


def _star(x, y, size, colour):
    """Four soft points, which still read as a star when it's three pixels wide."""
    r, w = size * 1.35, size * 0.42
    return (f'<path fill="{colour}" d="M{x} {y - r:.1f}Q{x + w:.1f} {y - w:.1f} {x + r:.1f} {y}Q{x + w:.1f} '
            f'{y + w:.1f} {x} {y + r:.1f}Q{x - w:.1f} {y + w:.1f} {x - r:.1f} {y}Q{x - w:.1f} {y - w:.1f} '
            f'{x} {y - r:.1f}z"/><circle cx="{x}" cy="{y}" r="{size * 0.62:.1f}" fill="{colour}"/>')


def sky(lit, wave=None):
    """Orion with this many stars lit. wave is how far a ping has travelled, 0 to 1."""
    full = lit == len(STARS)
    glow = "".join(f'<circle cx="{x}" cy="{y}" r="{size * 1.75:.1f}" fill="{LINE}" fill-opacity=".38"/>'
                   for x, y, size in STARS) if full else ""
    lines = "".join(
        f'<path d="M{STARS[a][0]} {STARS[a][1]}L{STARS[b][0]} {STARS[b][1]}" stroke-width="2.6" '
        f'stroke="{LINE if max(a, b) < lit else DIM}" stroke-opacity="{1 if full else 0.75 if max(a, b) < lit else 0.45}"/>'
        for a, b in LINES)
    stars = []
    for index, (x, y, size) in enumerate(STARS):
        colour = LIT if index < lit else DIM
        if wave is not None:
            away = math.hypot(x - HOME[0], y - HOME[1]) / 62
            near = max(0, 1 - abs(away - wave * 1.25) / 0.3)
            if near > 0.25:
                colour, size = PURPLE, size * (1 + 0.55 * near)
        stars.append(_star(x, y, size, colour))
    return _SVG.format(glow + lines + "".join(stars))


def comet(kind, step):
    """One moment of a comet's flight. Near us it's large, far away it's small."""
    along = step / (FRAMES[kind] - 1)
    away = 1 - along if kind == "receive" else along
    scale = 0.98 - 0.5 * away
    # The head travels between just off home and the upper right corner.
    near = HOME[0] + 9, HOME[1] - 9
    x, y = near[0] + (57 - near[0]) * away, near[1] + (7 - near[1]) * away
    turn = f"rotate(180 {x:.1f} {y:.1f}) " if kind == "receive" else ""
    place = f"{turn}translate({x - 44 * scale:.1f} {y - 20 * scale:.1f}) scale({scale:.2f})"
    # Home flares as a comet arrives or leaves.
    flare = 1 + 0.5 * max(0, 1 - away / 0.25)
    home = _star(HOME[0], HOME[1], HOME[2] * flare, LIT)
    return _SVG.format(_COMET.format(*COMETS[kind], place) + home)


def lit_stars(online, total):
    """How much of Orion to light for this many of your other devices.

    This computer counts too. All seven only when everything is online, and always at least one.
    """
    if online >= total:
        return len(STARS)
    return max(1, min(len(STARS) - 1, round(len(STARS) * (online + 1) / (total + 1))))


def resting(online, total):
    """The icon's name when nothing is happening."""
    return f"{PREFIX}sky-{lit_stars(online, total)}"


def frames(kind, online=0, total=0):
    """The names of the frames of one ping or flight."""
    if kind == "ping":
        return [f"{PREFIX}ping-{lit_stars(online, total)}-{step}" for step in range(FRAMES[kind])]
    return [f"{PREFIX}{kind}-{step}" for step in range(FRAMES[kind])]


def drawings():
    made = {"off": sky(0), "app": _SVG.format(_COMET.format(*COMETS["send"], ""))}
    for lit in range(1, len(STARS) + 1):
        made[f"sky-{lit}"] = sky(lit)
        for step in range(FRAMES["ping"]):
            made[f"ping-{lit}-{step}"] = sky(lit, step / (FRAMES["ping"] - 1))
    for kind in COMETS:
        made.update({f"{kind}-{step}": comet(kind, step) for step in range(FRAMES[kind])})
    return made


def write_all(target):
    os.makedirs(target, exist_ok=True)
    made = {PREFIX + name + ".svg": text for name, text in drawings().items()}
    for name, text in made.items():
        path = os.path.join(target, name)
        # Rewriting a file in place goes unnoticed by panels that remember icons. Replacing it doesn't.
        with open(path + ".new", "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(path + ".new", path)
    for name in os.listdir(target):
        if name.startswith(PREFIX) and name not in made:  # from an older version
            os.unlink(os.path.join(target, name))


def folder():
    """Where the drawings are. The installer makes them; a copy run from its repo makes its own."""
    installed = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "icons")
    if os.path.exists(os.path.join(installed, PREFIX + "sky-1.svg")):
        return installed
    made = os.path.join(core.cache_dir(), "icons")
    write_all(made)
    return made


def set_window_icon(window):
    try:
        window.set_icon_from_file(os.path.join(folder(), PREFIX + "app.svg"))
    except Exception as err:  # pylint: disable=broad-except
        print(f"no window icon: {err}")  # never worth failing to open for


if __name__ == "__main__":
    write_all(sys.argv[1])
